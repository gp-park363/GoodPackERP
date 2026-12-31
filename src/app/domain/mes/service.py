"""MES 실적·Split·결합·외주·Lot 이동 (설계서 8·9.2·15·16·17.4, 개발 계획 M5).

흐름 (데모 박스): 출력 → 인쇄 (사내) → 사급 출고 → 코팅·실크·은박 (외주, 직송) → 사내 반입
→ 합지 → 톰슨 → 탈지 Split → 박스 개체 Lot: 접착 → 조립(속지 투입) → 포장(완제품 Lot)
                              속지 개체 Lot: 재고 입고 → 조립에서 투입.

원칙 (17.1·17.5)
- 각자 자기 일만 입력: 외주 공정 실적은 외주사(포털) 또는 대리 입력. 사내 공정은 태블릿.
- 수량은 받는 쪽이 확인해 확정: 재공(Job Lot·개체 Lot)의 위치는 수령 확인으로만 바뀐다.
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.calc.process_price import won
from app.core import audit, clock, notify, numbering, setting
from app.core.auth.service import users_with_permission
from app.core.errors import BusinessError, NotFoundError
from app.core.files import FileObject
from app.domain.costing import period
from app.domain.masterdata import service as md
from app.domain.masterdata import tools
from app.domain.masterdata.models import (
    Asset,
    Item,
    ProductComponent,
    RoutingLine,
)
from app.domain.masterdata.sheet_size import NO_SIZE, SHEET_CATEGORIES, SheetSize
from app.domain.material import service as material
from app.domain.material.models import Delivery, StockLot
from app.domain.mes import rules
from app.domain.mes.models import LotMove, LotUsage, OutsourceOrder, PieceLot, WorkResult
from app.domain.production import planning, pricing
from app.domain.production.models import Job, JobItem, WorkOrder, WorkPlan
from app.domain.sales.models import SalesOrderLine

ZERO = Decimal(0)
Actor = material.Actor  # user_id, partner_id(포털), method, is_proxy

# ================================================================ 조회


def wo_by_code(db: Session, code: str) -> WorkOrder:
    """태블릿 바코드 스캔: 작업지시 번호로 찾는다."""
    wo = db.scalar(select(WorkOrder).where(WorkOrder.code == code.strip()))
    if wo is None:
        raise NotFoundError(f"작업지시 {code.strip()}을(를) 찾을 수 없어요.")
    return wo


def job_of(db: Session, wo: WorkOrder) -> Job:
    job = db.get(Job, wo.job_id)
    assert job is not None
    return job


def piece_of(db: Session, wo: WorkOrder) -> PieceLot | None:
    return db.get(PieceLot, wo.piece_lot_id) if wo.piece_lot_id else None


def os_of(db: Session, wo: WorkOrder) -> OutsourceOrder | None:
    """작업지시의 외주 발주 (취소한 것 빼고, 업체 변경 12/18)."""
    return db.scalar(
        select(OutsourceOrder).where(
            OutsourceOrder.work_order_id == wo.id, OutsourceOrder.status != "cancelled"
        )
    )


def chain(db: Session, wo: WorkOrder) -> list[WorkOrder]:
    """같은 흐름의 작업지시 (Split 전 Job 줄, 또는 같은 개체 Lot 줄) 순번순."""
    job = job_of(db, wo)
    return [w for w in job.work_orders if w.piece_lot_id == wo.piece_lot_id]


def next_wo(db: Session, wo: WorkOrder) -> WorkOrder | None:
    ws = chain(db, wo)
    later = [w for w in ws if w.routing_seq > wo.routing_seq and w.status != "cancelled"]
    return later[0] if later else None


def result_of(db: Session, wo: WorkOrder) -> WorkResult | None:
    return db.scalar(
        select(WorkResult).where(WorkResult.work_order_id == wo.id).order_by(WorkResult.id.desc())
    )


def results_of(db: Session, wo: WorkOrder) -> list[WorkResult]:
    """작업지시의 실적 전부, 넣은 순 (사내 공정은 교대·일자별로 나눠 넣는다, 12/23)."""
    return list(
        db.scalars(
            select(WorkResult).where(WorkResult.work_order_id == wo.id).order_by(WorkResult.id)
        )
    )


@dataclass(frozen=True)
class Totals:
    """작업지시 실적 합계 (나눠 넣은 실적을 더한 것)."""

    input_qty: Decimal
    good_qty: Decimal
    defect_qty: Decimal
    count: int

    @property
    def carry(self) -> Decimal:
        """투입했지만 아직 양품·불량으로 처리하지 않은 수량 (다음 입력에 이어진다)."""
        return max(self.input_qty - self.good_qty - self.defect_qty, ZERO)


def totals_of(results: Sequence[WorkResult]) -> Totals | None:
    if not results:
        return None
    return Totals(
        sum((r.input_qty for r in results), ZERO),
        sum((r.good_qty for r in results), ZERO),
        sum((r.defect_qty for r in results), ZERO),
        len(results),
    )


def totals(db: Session, wo: WorkOrder) -> Totals | None:
    return totals_of(results_of(db, wo))


def can_split_entry(wo: WorkOrder) -> bool:
    """실적을 나눠 넣을 수 있는 작업지시: 사내 공정 (외주·Split·출력은 한 번에)."""
    return not wo.is_outsourced and not is_split(wo) and wo.process_code != planning.PLATE


def holder(db: Session, wo: WorkOrder) -> int | None:
    """재공이 있는 외주처 (None = 사내)."""
    piece = piece_of(db, wo)
    return piece.holder_partner_id if piece else job_of(db, wo).wip_partner_id


def is_split(wo: WorkOrder) -> bool:
    """Split 지점 작업지시: 탈지(OP06) 또는 싸바리(OP09) 외주 입고 (2.3, 8.1)."""
    return wo.piece_lot_id is None and wo.process.is_split_point


@dataclass(frozen=True)
class WorkFile:
    label: str  # 판배열 / 디자인 확정 (품목)
    file_id: int
    name: str


OS_FILE_STATUSES = ("sent", "accepted", "adjust")  # 작업 중인 외주 발주만 내려받기


def work_files(db: Session, os: OutsourceOrder) -> list[WorkFile]:
    """외주처에 전달하는 작업 파일 (G5): 판 구성의 판배열 파일(목형실이 올림, 12/17)과
    품목별 디자인 확정 파일. 작업지시서는 포털 화면으로 본다."""
    wo = os_wo(db, os)
    job = job_of(db, wo)
    out: list[WorkFile] = []
    if job.layout.file_id is not None:
        obj = db.get(FileObject, job.layout.file_id)
        if obj is not None:
            out.append(WorkFile("판배열", obj.id, obj.original_name))
    for ji in job.items:
        d = ji.design
        if d is not None and d.confirmed_file_id is not None:
            obj = db.get(FileObject, d.confirmed_file_id)
            if obj is not None:
                out.append(WorkFile(f"디자인 확정 {ji.item.name}", obj.id, obj.original_name))
    return out


def work_file(db: Session, os: OutsourceOrder, file_id: int) -> FileObject:
    """외주처 작업 파일 내려받기 대상 확인: 작업 중인 외주 발주의 작업 파일만."""
    if os.status not in OS_FILE_STATUSES:
        raise BusinessError("작업이 끝났거나 아직 발주 전이라 작업 파일을 받을 수 없어요.")
    if file_id not in {f.file_id for f in work_files(db, os)}:
        raise NotFoundError("파일을 찾을 수 없어요.")
    obj = db.get(FileObject, file_id)
    assert obj is not None
    return obj


def split_wo(job: Job) -> WorkOrder | None:
    return next((w for w in job.work_orders if is_split(w) and w.status != "cancelled"), None)


def open_move(db: Session, job: Job, piece: PieceLot | None) -> LotMove | None:
    lot = LotMove.piece_lot_id == piece.id if piece else LotMove.piece_lot_id.is_(None)
    return db.scalar(
        select(LotMove).where(LotMove.job_id == job.id, lot, LotMove.status == "shipped")
    )


def input_qty(db: Session, wo: WorkOrder) -> Decimal:
    """기본 투입 수량 = 앞 공정 양품 (없으면 계획 수량). 출력(판)은 판 수."""
    if wo.process_code == planning.PLATE:
        return wo.planned_qty
    piece = piece_of(db, wo)
    if piece is not None:
        return piece.qty
    job = job_of(db, wo)
    return job.wip_qty if job.wip_qty is not None else wo.planned_qty


# ================================================================ 자재 차감·Lot 추적


def consume(
    db: Session,
    result: WorkResult,
    item: Item,
    qty: Decimal,
    customer_id: int | None = None,
    first: Sequence[StockLot] = (),
    size: SheetSize = NO_SIZE,
) -> Decimal:
    """재고 Lot에서 먼저 들어온 순으로 차감하고 사용 Lot을 남긴다. 모자란 수량을 돌려준다.
    투입 Lot을 스캔했으면(first) 그 Lot부터 쓴다 (15.2 투입 Lot 스캔).
    고객 전용 재고(선발주 원지)는 그 고객 Job만 쓰고, 그 고객 재고를 먼저 쓴다 (v1.4 3.10).
    외주처 보관 재고(직납 원지·원단)는 그 외주처 실적만 쓰고, 그 외주처 것을 먼저 쓴다 (14.5).
    원지·원단은 규격(장·폭)이 같은 Lot만 쓴다 (size = 판 구성에서 그 자재의 규격, 12/20)."""
    if item.category not in SHEET_CATEGORIES:
        size = NO_SIZE
    left = Decimal(qty)
    mine = StockLot.customer_id.is_(None)
    if customer_id is not None:
        mine = mine | (StockLot.customer_id == customer_id)
    at = result.partner_id
    here = StockLot.holder_partner_id.is_(None)
    if at is not None:
        here = here | (StockLot.holder_partner_id == at)
    rest = db.scalars(
        select(StockLot)
        .where(
            StockLot.item_id == item.id,
            StockLot.sheet_length.is_not_distinct_from(size.length),
            StockLot.sheet_width.is_not_distinct_from(size.width),
            StockLot.qty > 0,
            mine,
            here,
        )
        .order_by(
            StockLot.holder_partner_id.is_(None),
            StockLot.customer_id.is_(None),
            StockLot.received_on.nulls_last(),
            StockLot.id,
        )
    ).all()
    picked = [lot for lot in first if lot.item_id == item.id and lot.size == size]
    for lot in picked + [lot for lot in rest if lot not in picked]:
        if left <= 0:
            break
        take = min(lot.qty, left)
        lot.qty -= take
        left -= take
        db.add(
            LotUsage(
                result_id=result.id, stock_lot_id=lot.id, item_id=item.id, qty=take, kind="consume"
            )
        )
    if left > 0:  # 재고 부족분도 사용으로 남긴다 (원가는 현재 단가, Lot 추적 없음)
        db.add(LotUsage(result_id=result.id, item_id=item.id, qty=left, kind="consume"))
    return max(left, ZERO)


def _customer_of(db: Session, result: WorkResult) -> int | None:
    wo = db.get(WorkOrder, result.work_order_id)
    job = db.get(Job, wo.job_id) if wo else None
    return job.order.customer_id if job else None


def parse_lot_nos(text: str | None) -> list[str]:
    """스캐너 입력(줄바꿈·쉼표·공백 구분) → Lot 번호 목록."""
    return [t for t in re.split(r"[\s,]+", text or "") if t]


def scanned_lots(db: Session, lot_nos: Iterable[str], partner_id: int | None) -> list[StockLot]:
    """스캔한 투입 Lot 번호 → 재고 Lot. 없거나 다 쓴 Lot, 다른 보관처 Lot은 막는다."""
    lots: list[StockLot] = []
    for raw in lot_nos:
        no = raw.strip()
        if not no:
            continue
        lot = db.scalar(select(StockLot).where(func.upper(StockLot.lot_no) == no.upper()))
        if lot is None or lot.holder_partner_id not in (None, partner_id):
            raise BusinessError(f"Lot {no}을(를) 찾을 수 없어요.")
        if lot.qty <= 0:
            raise BusinessError(f"Lot {no}은(는) 남은 수량이 없어요.")
        if lot not in lots:
            lots.append(lot)
    return lots


def check_scanned(
    db: Session, wo: WorkOrder, scanned: Sequence[StockLot], needs: Mapping[int, Decimal]
) -> None:
    """스캔한 Lot은 이 공정 투입 자재·규격이어야 하고, 고객 전용 재고면 그 고객 Job이어야 한다."""
    wanted = {i for i, q in needs.items() if q > 0}
    job = job_of(db, wo)
    customer = job.order.customer_id
    for lot in scanned:
        if lot.item_id not in wanted:
            raise BusinessError(
                f"Lot {lot.lot_no}({lot.item.name})은(는) 이 공정 투입 자재가 아니에요."
            )
        size = job.layout.size_of(lot.item_id)
        if lot.item.category in SHEET_CATEGORIES and lot.size != size:
            raise BusinessError(
                f"Lot {lot.lot_no}은(는) 규격이 달라요: {lot.size_text or '규격 없음'} "
                f"(이 Job은 {size.text})."
            )
        if lot.customer_id not in (None, customer):
            raise BusinessError(f"Lot {lot.lot_no}은(는) 다른 고객 전용 재고예요.")


def _consume_all(
    db: Session,
    result: WorkResult,
    needs: Mapping[int, Decimal],
    warnings: list[str],
    scanned: Sequence[StockLot] = (),
) -> None:
    """공정 자재 차감 (스캔한 Lot부터). 투입 자재 중 스캔 안 한 것이 있으면 경고한다
    (합지 = 원지·원단 두 자재 맞춤)."""
    wanted = {i for i, q in needs.items() if q > 0}
    customer = _customer_of(db, result)
    used_by = db.get(WorkOrder, result.work_order_id)
    lay = job_of(db, used_by).layout if used_by else None
    if scanned:
        got = {lot.item_id for lot in scanned}
        for item_id in sorted(wanted - got):
            item = db.get(Item, item_id)
            warnings.append(f"{item.name if item else item_id} 투입 Lot을 스캔하지 않았어요")
    for item_id, qty in needs.items():
        if qty <= 0:
            continue
        item = db.get(Item, item_id)
        assert item is not None
        size = lay.size_of(item_id) if lay else NO_SIZE
        short = consume(db, result, item, qty, customer, scanned, size)
        if short > 0:
            spec = f" {size.text}" if item.category in SHEET_CATEGORIES else ""
            warnings.append(
                f"{item.name}{spec} 재고 부족 {short:,.0f}{item.base_unit} (차감 못 함)"
            )


def startable_qty(db: Session, wo: WorkOrder) -> Decimal | None:
    """착수 가능 수량 = MIN(본체 수량, 구성품 가용 ÷ 소요량) (9.2). 개체 작업지시만."""
    piece = piece_of(db, wo)
    if piece is None:
        return None
    done = totals(db, wo) if wo.status == "working" else None  # 나눠 넣은 실적이 쓴 몫
    qty = max(piece.qty - (done.good_qty if done else ZERO), ZERO)
    for b in db.scalars(
        select(ProductComponent).where(
            ProductComponent.parent_item_id == piece.item_id,
            ProductComponent.input_process_code == wo.process_code,
        )
    ):
        if b.child.category == "I" and b.qty > 0:
            qty = min(
                qty,
                (material.on_hand(db, b.child_item_id) / b.qty).to_integral_value(
                    rounding="ROUND_FLOOR"
                ),
            )
    return qty


# ================================================================ 공정 실적 (15.2)


def _check_flow(db: Session, wo: WorkOrder, actor: Actor) -> None:
    job = job_of(db, wo)
    if wo.status in ("done", "cancelled"):
        raise BusinessError(f"{wo.code}은(는) 이미 실적이 있어요.")
    if is_split(wo):
        raise BusinessError(
            f"{wo.process.name}은(는) Split이에요. 품목별 양품을 확정해 주세요"
            + (" (외주사 포털)." if wo.is_outsourced else " (Split 화면).")
        )
    if job.status == "hold":
        raise BusinessError(f"Job 보류 중이에요: {job.hold_reason or ''}")
    before = [
        w
        for w in chain(db, wo)
        if w.routing_seq < wo.routing_seq and w.status not in ("done", "cancelled")
    ]
    if before:
        raise BusinessError(f"앞 공정 {before[0].code} {before[0].process.name} 실적이 먼저예요.")
    if job.parent_job_id is not None and wo.piece_lot_id is None:  # 분할 납품 후공정 Lot
        from app.domain.production import lots

        why = lots.print_unmet(db, job)
        if why:
            raise BusinessError(f"{why}: 인쇄가 끝나야 후공정을 시작해요.")
    where = holder(db, wo)
    if wo.is_outsourced:
        if actor.partner_id is not None and actor.partner_id != wo.partner_id:
            raise NotFoundError("작업지시를 찾을 수 없어요.")
        if actor.partner_id is None and not actor.is_proxy:
            raise BusinessError(
                "외주 공정 실적은 외주사가 포털에서 넣어요.", "전화로 받았으면 대리 입력으로요."
            )
        if where != wo.partner_id and wo.process_code != planning.PLATE:
            raise BusinessError("외주처가 아직 수령 확인을 하지 않았어요.")
        # 외주 공정도 쓸 금형·판이 준비돼야 실적을 넣는다 (12/17)
        unmet = planning.prep_unmet(job_of(db, wo), wo)
        if unmet:
            raise BusinessError("착수 조건이 안 됐어요: " + ", ".join(unmet))
    else:
        if actor.partner_id is not None:
            raise NotFoundError("작업지시를 찾을 수 없어요.")
        # 이미 시작한 출력은 시작할 때 조건을 봤다 (그 뒤 계획이 바뀌어도 완료는 넣는다, 12/31)
        started = wo.process_code == planning.PLATE and wo.status in ("working", "remake")
        if wo.process_code in (planning.PLATE, planning.PRINT, "OP03", "OP05") and not started:
            unmet = [u for u in planning.start_conditions(db, wo) if not u.startswith("출력(OP00)")]
            if unmet:
                raise BusinessError("착수 조건이 안 됐어요: " + ", ".join(unmet))
        if where is not None and wo.process_code != planning.PLATE:
            raise BusinessError("재공이 외주처에 있어요. 사내 반입 수령 확인을 먼저 해 주세요.")


def record_result(
    db: Session,
    wo: WorkOrder,
    actor: Actor,
    *,
    input_qty: Decimal,
    good_qty: Decimal,
    defect_qty: Decimal = ZERO,
    defect_reason: str | None = None,
    equipment_id: int | None = None,
    started_at: datetime | None = None,
    note: str | None = None,
    lot_nos: Iterable[str] = (),
    photo_file_id: int | None = None,
    close: bool = True,
) -> tuple[WorkResult, list[str]]:
    """실적 확정 → 작업지시 완료, 재공 수량 갱신, 자재·구성품 차감, 자산 사용횟수 누적.

    close=False = 중간 실적 (12/23): 교대·일자별로 나눠 넣는다. 자재·구성품 차감과 자산
    사용횟수는 넣을 때마다, 재공 수량·다음 공정은 마감(close=True) 때 실적 합계로.
    마감은 마지막 몫과 함께, 또는 이미 넣은 실적만으로(수량 0) 한다.

    lot_nos: 투입 자재 Lot 바코드 스캔 (선택). 그 Lot부터 차감하고 자재가 맞는지 확인한다."""
    _check_flow(db, wo, actor)
    if not close and not can_split_entry(wo):
        raise BusinessError("외주·Split·출력 실적은 한 번에 넣어요.")
    scanned = scanned_lots(db, lot_nos, wo.partner_id if wo.is_outsourced else None)
    period.ensure_open(db, clock.today(), "실적 입력")
    prior = results_of(db, wo)
    done = totals_of(prior)
    carry = done.carry if done else ZERO  # 앞서 투입하고 아직 처리하지 않은 수량
    close_only = close and bool(prior) and input_qty == good_qty == defect_qty == 0
    nothing = input_qty == 0 and good_qty + defect_qty == 0
    if min(input_qty, good_qty, defect_qty) < 0 or (nothing and not close_only):
        raise BusinessError("수량을 확인해 주세요.")
    if good_qty + defect_qty > input_qty + carry:
        raise BusinessError(
            "양품 + 불량이 투입보다 많아요."
            + (f" (앞서 투입하고 남은 {carry:,.0f} 포함)" if carry else "")
        )
    if defect_qty > 0 and not defect_reason:
        raise BusinessError("불량 사유를 골라 주세요.")
    limit = startable_qty(db, wo)
    if limit is not None and good_qty > limit:
        raise BusinessError(f"착수 가능 수량은 {limit:,.0f}EA예요 (구성품 가용 재고 기준).")
    if scanned:
        check_scanned(db, wo, scanned, material_needs(db, wo, input_qty, good_qty))
    job, piece = job_of(db, wo), piece_of(db, wo)
    now = clock.now()
    res = WorkResult(
        work_order_id=wo.id,
        input_qty=input_qty,
        good_qty=good_qty,
        defect_qty=defect_qty,
        defect_reason=defect_reason,
        worker_user_id=actor.user_id if actor.partner_id is None else None,
        partner_id=wo.partner_id if wo.is_outsourced else None,
        is_proxy=actor.is_proxy,
        equipment_id=equipment_id,
        started_at=started_at or wo.started_at or now,
        ended_at=now,
        note=note,
        photo_file_id=photo_file_id,  # 불량 사진 (선택)
        **_result_price(db, wo, prior),
    )
    db.add(res)
    db.flush()
    wo.started_at = wo.started_at or res.started_at
    plan = db.scalar(select(WorkPlan).where(WorkPlan.work_order_id == wo.id))
    warnings: list[str] = []
    if not close:  # 중간 실적: 이번 몫만 차감, 작업지시는 작업 중
        wo.status = "working"
        if plan is not None and plan.status in ("planned", "confirmed"):
            plan.status = "running"
        if piece is None:
            _after_sheet_result(db, job, wo, res, warnings, scanned)
        else:
            _after_piece_result(db, job, piece, wo, res, warnings, scanned)
        total = totals_of([*prior, res])
        assert total is not None
        audit.record(
            db,
            "result_part",
            "work_order",
            wo.id,
            summary=f"{wo.code} 중간 실적 {total.count}번째 투입 {input_qty:,.0f} "
            f"양품 {good_qty:,.0f} 불량 {defect_qty:,.0f} (누계 양품 {total.good_qty:,.0f})",
        )
        return res, warnings
    wo.status, wo.done_at = "done", now
    if plan is not None:  # 작업계획 완료 (모든 공정, 12/16)
        plan.status = "done"
    if wo.is_outsourced:
        finish_os(db, wo)
    total = totals_of([*prior, res])
    assert total is not None
    if piece is None:
        _after_sheet_result(db, job, wo, res, warnings, scanned, wip=total.good_qty)
    else:
        _after_piece_result(db, job, piece, wo, res, warnings, scanned, done=total.good_qty)
    from app.domain.production import lots  # 분할 납품: 인쇄 양품 맞춤, 모두 투입되면 모 Job 종료

    if job.parent_job_id is None:
        lots.after_parent_result(db, job)
    else:
        lots.after_lot_result(db, job)
    audit.record(
        db,
        "result",
        "work_order",
        wo.id,
        summary=f"{wo.code} 투입 {total.input_qty:,.0f} 양품 {total.good_qty:,.0f} "
        f"불량 {total.defect_qty:,.0f}"
        + (f" (실적 {total.count}번 합계)" if total.count > 1 else "")
        + (" (대리)" if actor.is_proxy else ""),
    )
    return res, warnings


def _result_price(db: Session, wo: WorkOrder, prior: Sequence[WorkResult]) -> dict[str, Any]:
    """실적에 남길 판형·사내 단가 (12/31). 나눠 넣은 실적은 앞 실적의 단가를 잇는다:
    한 작업의 금액은 합계 수량으로 한 번 계산하므로. 다시 출력은 그때의 단가."""
    out: dict[str, Any] = {}
    plate = wo.process_code == planning.PLATE
    if plate:
        press = pricing.context(db, job_of(db, wo)).press
        out["press"] = press if press in ("dg", "hl") else None
    if not wo.is_outsourced:
        kept = None if plate else next((r.price_terms for r in prior if r.price_terms), None)
        out["price_terms"] = kept or pricing.dump(pricing.inhouse_terms(db, wo))
    return out


def _return_usage(db: Session, res: WorkResult) -> None:
    """실적에서 뺀 자재·구성품을 그 Lot에 되돌린다."""
    for u in db.scalars(select(LotUsage).where(LotUsage.result_id == res.id)):
        if u.kind == "consume" and u.stock_lot_id is not None:
            lot = db.get(StockLot, u.stock_lot_id)
            if lot is not None:
                lot.qty += u.qty
        db.delete(u)
    db.flush()  # 실적보다 사용 기록을 먼저 지운다 (외래 키)


def undo_plate(db: Session, wo: WorkOrder) -> WorkResult | None:
    """출력 완료 취소 (12/31): 마지막 출력 실적을 지우고 판재를 되돌린다 (사내 출력만)."""
    results = results_of(db, wo)
    if not results or wo.is_outsourced:
        return None
    period.ensure_open(db, clock.today(), "실적 취소")
    res = results[-1]
    _return_usage(db, res)
    db.delete(res)
    db.flush()
    return res


def undo_part(db: Session, wo: WorkOrder, actor: Actor) -> WorkResult:
    """마감 전 마지막 중간 실적 취소 (12/23): 차감한 자재·구성품을 그 Lot에 되돌리고
    자산 사용횟수를 빼고 실적을 지운다."""
    if wo.status != "working" or not can_split_entry(wo):
        raise BusinessError("마감 전 중간 실적만 취소할 수 있어요.")
    if actor.partner_id is not None:
        raise NotFoundError("작업지시를 찾을 수 없어요.")
    period.ensure_open(db, clock.today(), "실적 취소")
    results = results_of(db, wo)
    if not results:
        raise BusinessError("취소할 실적이 없어요.")
    res = results[-1]
    _return_usage(db, res)
    hit = ASSET_OF_PROCESS.get(wo.process_code)
    if hit is not None and res.input_qty:
        for a in assets_for(db, job_of(db, wo), wo):
            a.use_count = max((a.use_count or 0) - int(res.input_qty), 0)
    summary = (
        f"{wo.code} 중간 실적 취소 투입 {res.input_qty:,.0f} 양품 {res.good_qty:,.0f} "
        f"불량 {res.defect_qty:,.0f}"
    )
    db.delete(res)
    db.flush()
    if len(results) == 1:  # 남은 실적이 없으면 다시 대기
        wo.status, wo.started_at = "waiting", None
        plan = db.scalar(select(WorkPlan).where(WorkPlan.work_order_id == wo.id))
        if plan is not None and plan.status == "running":
            plan.status = "confirmed"
    audit.record(db, "result_undo", "work_order", wo.id, summary=summary)
    return res


def _after_sheet_result(
    db: Session,
    job: Job,
    wo: WorkOrder,
    res: WorkResult,
    warnings: list[str],
    scanned: Sequence[StockLot] = (),
    wip: Decimal | None = None,
) -> None:
    """시트 공정 실적 뒤. wip = 마감 때 실적 합계 양품 (중간 실적이면 None: 재공은 그대로)."""
    if job.status in ("created", "preparing", "ready"):
        job.status = "running"
        for ji in job.items:
            if ji.order_line.status in ("confirmed", "preparing", "ready"):
                ji.order_line.status = "producing"
    needs = material_needs(db, wo, res.input_qty, res.good_qty)
    if wo.process_code == planning.PLATE:
        _consume_all(db, res, needs, warnings, scanned)
        return
    if wip is not None:
        job.wip_qty = wip  # Job Lot 재공 = 이 공정 양품 합계 (7.6)
        if wo.process_code == planning.PRINT:
            plate = planning.wo_of(job, planning.PLATE)
            if plate is not None:
                plate.note = "인쇄 완료: 판 폐기"  # 기본은 OP01 완료 시 폐기 (11.3)
    _consume_all(db, res, needs, warnings, scanned)
    _count_assets(db, job, wo, res, warnings)


def material_needs(
    db: Session, wo: WorkOrder, input_qty: Decimal, good_qty: Decimal
) -> dict[int, Decimal]:
    """이 공정 실적으로 차감할 자재 (품목 id → 수량).

    출력 = 판형의 사용 판재(불량 판도 썼다. 정한 판재가 없으면 빼지 않는다),
    첫 시트 공정 = 원지·원단(무지면 톰슨 등), 합지 = 합지 원단,
    개체 공정 = 그 공정에서 넣는 구성품(양품 기준). 잉크·접착제 등 공정 원료는
    재고 차감 없이 원료비로 원가에 잡는다 (v1.4 3.4)."""
    needs: dict[int, Decimal] = {}
    piece = piece_of(db, wo)
    if piece is not None:
        for b in db.scalars(
            select(ProductComponent).where(
                ProductComponent.parent_item_id == piece.item_id,
                ProductComponent.input_process_code == wo.process_code,
            )
        ):
            needs[b.child_item_id] = needs.get(b.child_item_id, ZERO) + b.qty * good_qty
        return needs
    if wo.process_code == planning.PLATE:
        if wo.is_outsourced:  # 외부 출력: 출력소가 판재를 쓴다 (12/31)
            return needs
        for pm in md.plate_materials(db, wo.process_detail_id):
            needs[pm.item_id] = needs.get(pm.item_id, ZERO) + pm.qty_per_unit * input_qty
        return needs
    job = job_of(db, wo)
    lay = job.layout
    first = next(
        (
            w
            for w in job.work_orders
            if w.process_code != planning.PLATE and w.status != "cancelled"
        ),
        None,
    )
    # 분할 납품 후공정 Lot은 모 Job이 인쇄한 시트를 쓴다 (원지는 모 Job 인쇄 때 뺐다, 12/18)
    parent = db.get(Job, job.parent_job_id) if job.parent_job_id else None
    printed = parent is not None and any(w.status != "cancelled" for w in parent.work_orders)
    if lay.sheet_item_id and first is not None and first.id == wo.id and not printed:
        needs[lay.sheet_item_id] = input_qty
    if wo.process_code == "OP04" and lay.liner_item_id:
        needs[lay.liner_item_id] = input_qty
    return needs


def input_items(db: Session, wo: WorkOrder) -> list[Item]:
    """투입 Lot을 스캔할 자재 (실적 화면 안내)."""
    ids = material_needs(db, wo, Decimal(1), Decimal(1))
    return [i for i in (db.get(Item, k) for k in ids) if i is not None]


# 공정 → 그 공정에서 쓰는 금형·판 자산 (19장): 투입 시트 수만큼 사용횟수가 쌓인다
ASSET_OF_PROCESS = {"OP01": ("MP", "수지판"), "OP03": ("MT", "박·형압판"), "OP05": ("MD", "목형")}


def assets_for(db: Session, job: Job, wo: WorkOrder) -> list[Asset]:
    """그 공정에서 쓰는 금형·판 = Job 판배열의 그 칸에 연결된 것 (12/17, 판배열 n : 판 1).
    박·형압판은 작업지시 세부 공정 칸 → 세부 공정 없는 칸 순."""
    hit = ASSET_OF_PROCESS.get(wo.process_code)
    if hit is None:
        return []
    detail = wo.process_detail_id if hit[0] == "MT" else None
    a = tools.tool(db, job.layout_id, hit[0], detail)
    return [a] if a is not None else []


def _count_assets(
    db: Session, job: Job, wo: WorkOrder, res: WorkResult, warnings: list[str]
) -> None:
    """판 구성·품목에 붙은 자산의 사용횟수 (15.2). 박·형압판은 세부 공정(금박·형압 …)도 맞아야."""
    hit = ASSET_OF_PROCESS.get(wo.process_code)
    if hit is None or not res.input_qty:
        return
    label = hit[1]
    for a in assets_for(db, job, wo):
        a.use_count = (a.use_count or 0) + int(res.input_qty)
        if a.life_count and a.use_count >= a.life_count:
            warnings.append(f"{label} {a.code} 사용 한도 도달 ({a.use_count:,}/{a.life_count:,})")


def _after_piece_result(
    db: Session,
    job: Job,
    piece: PieceLot,
    wo: WorkOrder,
    res: WorkResult,
    warnings: list[str],
    scanned: Sequence[StockLot] = (),
    done: Decimal | None = None,
) -> None:
    """개체 공정 실적 뒤. done = 마감 때 실적 합계 양품 (중간 실적이면 None)."""
    if done is not None:
        piece.qty = done
    _consume_all(db, res, material_needs(db, wo, res.input_qty, res.good_qty), warnings, scanned)
    db.add(
        LotUsage(
            result_id=res.id, piece_lot_id=piece.id, item_id=piece.item_id, qty=res.good_qty,
            kind="consume",
        )
    )  # fmt: skip
    if done is not None and next_wo(db, wo) is None:
        _finish_piece(db, piece, res, wo)


def _finish_piece(db: Session, piece: PieceLot, res: WorkResult | None, wo: WorkOrder) -> StockLot:
    """마지막 공정(포장) 또는 Split 후 공정이 없는 품목 → 재고 Lot 입고.
    사내 재고는 그 공정의 완료 재고 위치에 먼저 쌓인다. 출하팀이 필요할 때 옮긴다 (12/14)."""
    lot = StockLot(
        lot_no=piece.code,
        item_id=piece.item_id,
        qty=piece.qty,
        received_on=clock.today(),
        holder_partner_id=piece.holder_partner_id,  # 외주처 Split이면 그 외주처 재고 (직납)
        location_id=None
        if piece.holder_partner_id
        else md.process_stock_location(db, wo.process_code).id,
    )
    db.add(lot)
    db.flush()
    if res is not None:
        db.add(
            LotUsage(
                result_id=res.id, stock_lot_id=lot.id, item_id=piece.item_id, qty=piece.qty,
                kind="output",
            )
        )  # fmt: skip
    piece.status = "stocked" if res is None else "done"
    if piece.order_line_id:
        line = db.get(SalesOrderLine, piece.order_line_id)
        if line is not None and line.status not in ("shipped", "cancelled"):
            line.status = "produced"
    return lot


# ================================================================ Split (8장)


@dataclass
class SplitRow:
    ji: JobItem
    expected: Decimal  # 완료 시트 × 조


def split_preview(db: Session, job: Job, done_sheets: Decimal) -> list[SplitRow]:
    return [SplitRow(ji, Decimal(done_sheets) * ji.up) for ji in job.items]


@dataclass(frozen=True)
class PostStep:
    """Split 뒤 작업지시 한 줄 (품목 라우팅 줄 또는 붙인 포장)."""

    seq: int
    process_code: str
    process_detail_id: int | None = None
    is_outsourced: bool = False
    partner_id: int | None = None


def _post_split_steps(db: Session, ji: JobItem, post: list[RoutingLine]) -> list[PostStep]:
    """Split 뒤 공정. 포장은 공정이 아니다 (12/23): 예전 라우팅에 남은 포장 줄은 뺀다.
    포장 정보는 마지막 공정(접착·조립) 실적에서, 탈지가 마지막이면 Split 뒤 품목별로 넣는다."""
    return [
        PostStep(ln.seq, ln.process_code, ln.process_detail_id, ln.is_outsourced, ln.partner_id)
        for ln in post
        if ln.process_code != rules.PACK
    ]


def split(
    db: Session,
    job: Job,
    actor: Actor,
    *,
    input_sheets: Decimal,
    done_sheets: Decimal,
    rows: Mapping[int, tuple[Decimal, Decimal]],
    diff_reason: str | None = None,
) -> list[PieceLot]:
    """Split 실적: 품목별 양품·불량 확정 → 개체 Lot, Split 후 작업지시 또는 재고 입고.

    탈지(OP06)는 사내 태블릿, 싸바리(OP09)는 외주 입고 때 외주사가 포털에서 (8.1, 17.4).
    외주처 Split의 개체 Lot·재고는 그 외주처에 있다: 사내 반입하거나 고객에게 직납한다.
    """
    wo = split_wo(job)
    if wo is None:
        raise BusinessError("이 Job에는 Split 공정(탈지·싸바리)이 없어요.")
    if wo.status == "done":
        raise BusinessError("이미 Split 했어요.")
    if job.status == "hold":
        raise BusinessError(f"Job 보류 중이에요: {job.hold_reason or ''}")
    before = [
        w
        for w in chain(db, wo)
        if w.routing_seq < wo.routing_seq and w.status not in ("done", "cancelled")
    ]
    if before:
        raise BusinessError(f"앞 공정 {before[0].code} {before[0].process.name} 실적이 먼저예요.")
    partner_id = wo.partner_id if wo.is_outsourced else None
    if partner_id is not None:
        if actor.partner_id is not None and actor.partner_id != partner_id:
            raise NotFoundError("작업지시를 찾을 수 없어요.")
        if actor.partner_id is None and not actor.is_proxy:
            raise BusinessError(
                f"{wo.process.name} Split은 외주사가 포털에서 넣어요.",
                "전화로 받았으면 대리 입력으로요.",
            )
        if job.wip_partner_id != partner_id:
            raise BusinessError("외주처가 아직 수령 확인을 하지 않았어요.")
    else:
        if actor.partner_id is not None:
            raise NotFoundError("작업지시를 찾을 수 없어요.")
        if job.wip_partner_id is not None:
            raise BusinessError("재공이 외주처에 있어요. 사내 반입 수령 확인을 먼저 해 주세요.")
    if done_sheets <= 0 or done_sheets > input_sheets:
        raise BusinessError("완료 시트를 확인해 주세요.")
    preview = split_preview(db, job, done_sheets)
    for r in preview:
        good, defect = rows.get(r.ji.item_id, (ZERO, ZERO))
        if good < 0 or defect < 0:
            raise BusinessError("수량을 확인해 주세요.")
        if good + defect != r.expected and not diff_reason:
            raise BusinessError(
                f"{r.ji.item.name}: 양품+불량({good + defect:,.0f})이 예상 개체 수"
                f"({r.expected:,.0f})와 달라요. 차이 사유를 넣어 주세요."
            )
    now = clock.now()
    res = WorkResult(
        work_order_id=wo.id,
        input_qty=input_sheets,
        good_qty=done_sheets,
        defect_qty=input_sheets - done_sheets,
        worker_user_id=actor.user_id if actor.partner_id is None else None,
        partner_id=partner_id,
        is_proxy=actor.is_proxy,
        started_at=wo.started_at or now,
        ended_at=now,
        note=diff_reason,
        **_result_price(db, wo, []),
    )
    db.add(res)
    db.flush()
    wo.status, wo.done_at = "done", now
    wo.started_at = wo.started_at or res.started_at
    if partner_id is not None:
        finish_os(db, wo)
    pieces: list[PieceLot] = []
    for r in preview:
        good, defect = rows.get(r.ji.item_id, (ZERO, ZERO))
        piece = PieceLot(
            code=numbering.next_number(db, "piece_lot", job_no=job.code),
            job_id=job.id,
            item_id=r.ji.item_id,
            order_line_id=r.ji.order_line_id,
            up=r.ji.up,
            expected_qty=r.expected,
            good_qty=good,
            defect_qty=defect,
            diff_reason=diff_reason if good + defect != r.expected else None,
            qty=good,
            status="wip",
            holder_partner_id=partner_id,
        )
        db.add(piece)
        db.flush()
        db.add(
            LotUsage(
                result_id=res.id, piece_lot_id=piece.id, item_id=piece.item_id, qty=good,
                kind="output",
            )
        )  # fmt: skip
        post = [
            ln
            for ln in db.scalars(
                select(RoutingLine)
                .where(RoutingLine.item_id == r.ji.item_id)
                .order_by(RoutingLine.seq)
            )
            if ln.process.after_split
        ]
        post = _post_split_steps(db, r.ji, post)
        for ln in post:
            job.work_orders.append(
                WorkOrder(
                    code=numbering.next_number(
                        db, "work_order", parent_no=piece.code, routing_seq=ln.seq
                    ),
                    piece_lot_id=piece.id,
                    routing_seq=ln.seq,
                    process_code=ln.process_code,
                    process_detail_id=ln.process_detail_id,
                    is_outsourced=ln.is_outsourced,
                    partner_id=ln.partner_id,
                    planned_qty=good,
                    unit_code="EA",
                    status="waiting",
                )
            )
        db.flush()
        if not post:
            _finish_piece(db, piece, None, wo)  # Split 후 공정 없음 → 재고 입고 (속지)
        pieces.append(piece)
    job.status, job.wip_qty, job.wip_partner_id = (
        "split",
        ZERO,
        None,
    )  # 이제 개체 Lot이 위치를 갖는다
    create_outsource_orders(db, job)  # Split 후 외주 줄 (싸바리·조립 외주 등)
    audit.record(
        db,
        "split",
        "job",
        job.id,
        summary=f"{job.code} 완료 {done_sheets:,.0f}매 → "
        + ", ".join(f"{p.code} {p.good_qty:,.0f}EA" for p in pieces)
        + (" (대리)" if actor.is_proxy else ""),
    )
    return pieces


# ================================================================ 외주 발주 (16장)


PRICE_SOURCE = {
    "partner": "외주처 단가",
    "general": "사내 공정 단가",
    "none": "단가 입력 필요",
    "manual": "직접 입력",
}


@dataclass
class OsPrice:
    unit_price: Decimal
    amount: Decimal
    qty: Decimal  # 과금 수량 (공정단가표 과금 단위)
    unit: str | None
    source: str
    at_min: bool = False  # 최소 정산 적용


def _os_price(p: pricing.Priced) -> OsPrice:
    return OsPrice(p.unit_price, p.amount, p.qty, p.unit, p.source, p.at_min)


def os_price(
    db: Session, wo: WorkOrder, qty: Decimal | None = None, *, on: date | None = None
) -> OsPrice:
    """지금 단가표의 외주 단가 (12/17, 12/31): 외주처 단가 → 사내 단가 → 단가 입력 필요
    (pricing.outsource). 외주처 단가는 영업이 관리한다. 이미 낸 발주는 kept_price."""
    return _os_price(pricing.outsource(db, wo, wo.planned_qty if qty is None else qty, on))


def kept_price(db: Session, os: OutsourceOrder, qty: Decimal) -> OsPrice:
    """발주에 남긴 단가로 이 수량의 금액 (12/31): 정산, 발주 수량이 바뀔 때.

    - 단가표로 낸 발주: 그때의 단가 줄 그대로 (구간·최소 금액 포함)
    - 직접 입력: 넣은 금액 그대로. 수량이 다르면 수량 비율로, 단가 없이 금액만 넣었으면 정액
    - 단가 입력 필요로 남은 발주: 정한 단가가 없으므로 지금 단가표"""
    if os.price_source == "manual":
        amount = os.amount
        if os.unit_price and os.qty and qty != os.qty:
            amount = won(os.amount * qty / os.qty)
        return OsPrice(os.unit_price, amount, qty, os.unit_code, "manual")
    t = pricing.load(os.price_terms)
    wo = os_wo(db, os)
    return _os_price(pricing.priced(db, wo, qty, t)) if t else os_price(db, wo, qty)


def _keep(db: Session, os: OutsourceOrder, wo: WorkOrder) -> OsPrice:
    """지금 단가표의 단가를 발주에 넣고, 쓴 단가 줄을 함께 남긴다."""
    t = pricing.outsource_terms(db, wo)
    p = _os_price(pricing.priced(db, wo, os.qty, t))
    os.unit_price, os.amount, os.price_source = p.unit_price, p.amount, p.source
    os.price_terms = pricing.dump(t)
    return p


def change_qty(db: Session, os: OutsourceOrder, qty: Decimal) -> None:
    """발주 수량이 바뀌면 (분할 Lot 시트 조정) 남긴 단가로 금액을 다시."""
    p = kept_price(db, os, qty)
    os.qty, os.unit_price, os.amount = qty, p.unit_price, p.amount


def apply_price(db: Session, os: OutsourceOrder) -> OsPrice:
    """작성 중 외주 발주에 단가를 (다시) 넣는다."""
    if os.status != "draft":
        raise BusinessError("작성 상태 외주 발주만 단가를 바꿀 수 있어요.")
    p = _keep(db, os, os_wo(db, os))
    audit.record(
        db, "price", "outsource_order", os.id,
        summary=f"{os.code} {PRICE_SOURCE[p.source]} {p.amount:,.0f}원",
    )  # fmt: skip
    return p


def set_price(db: Session, os: OutsourceOrder, unit_price: Decimal, amount: Decimal) -> None:
    """외주 담당이 단가·금액을 직접 넣는다 (업체 견적 등)."""
    if os.status != "draft":
        raise BusinessError("작성 상태 외주 발주만 단가를 바꿀 수 있어요.")
    if unit_price < 0 or amount < 0:
        raise BusinessError("단가·금액은 0 이상이어야 해요.")
    os.unit_price, os.amount, os.price_source = unit_price, amount, "manual"
    os.price_terms = None
    audit.record(
        db, "price", "outsource_order", os.id, summary=f"{os.code} 직접 입력 {amount:,.0f}원"
    )


def create_outsource_orders(db: Session, job: Job) -> list[OutsourceOrder]:
    """외주 작업지시마다 외주 발주 (12/17): 영업이 관리하는 외주처 단가가 있으면 바로 외주처에
    보낸다(자동 발주). 사내 단가·단가 입력 필요이거나 보낼 수 없는 관문(디자인 컨펌 전 등)이면
    작성으로 두고 외주 담당·외주 단가 담당(영업)에 알린다."""
    made, held = [], []
    for wo in job.work_orders:
        if not wo.is_outsourced or not wo.partner_id or os_of(db, wo) is not None:
            continue
        os = OutsourceOrder(
            code=numbering.next_number(db, "outsource_order"),
            partner_id=wo.partner_id,
            work_order_id=wo.id,
            qty=wo.planned_qty,
            unit_code=wo.unit_code,
            required_date=job.due_date,
            status="draft",
        )
        p = _keep(db, os, wo)
        db.add(os)
        db.flush()
        made.append(os)
        why = None if p.source == "partner" else PRICE_SOURCE[p.source]
        if why is None:
            sp = db.begin_nested()
            try:
                send_os(db, os)
                sp.commit()
            except BusinessError as e:
                sp.rollback()
                why = e.message
        if why:
            held.append(f"{os.code} {wo.process.name}: {why}")
    if held:
        # 외주 발주 담당은 임시 저장 목록으로, 외주 단가 담당(영업)은 외주 발주를 못 여니
        # 공정 대장으로 (12/23)
        senders = set(users_with_permission(db, "outsource.order"))  # 외주 발주 = 영업 (12/24)
        rate_perm = "masterdata.rate.outsource"
        raters = set(users_with_permission(db, rate_perm, explicit=True)) - senders
        body = "자동으로 보내지 못했어요. 단가 확인 후 보내 주세요.\n" + "\n".join(held)
        for ids, link in (
            (senders, "/outsource/orders?status=draft"),
            (raters, "/masterdata/outsource-rates"),
        ):
            if ids:
                notify.notify(
                    db,
                    "os.draft",
                    f"외주 발주 확인 필요 {job.code}",
                    body=body,
                    link=link,
                    entity="job",
                    entity_id=job.id,
                    user_ids=sorted(ids),
                )
    return made


def plate_due(db: Session, print_date: date) -> date:
    return print_date - timedelta(days=setting.get(db, setting.PLATE_OS_LEAD_DAYS))


def on_print_date(db: Session, job: Job, print_date: date) -> list[str]:
    """인쇄 편성·이동 → 외부 출력(출력소) 요청 완료일을 인쇄 예정일 − 여유로 (설계서 11.3·23.2 #14).

    이미 보낸 발주면 출력소 포털로 납기 변경을 알린다.
    """
    out = []
    for wo in job.work_orders:
        if wo.process_code != planning.PLATE or not wo.is_outsourced:
            continue
        os = os_of(db, wo)
        if os is None or os.status in ("done", "cancelled", "rejected"):
            continue
        due = plate_due(db, print_date)
        if os.required_date == due:
            continue
        os.required_date = due
        if os.status != "draft":
            notify.notify(
                db,
                "os.due_change",
                f"납기 변경 {os.code}",
                body=f"인쇄 계획이 바뀌어 요청 완료일이 {due:%m/%d}이 됐어요.",
                link=f"/os/{os.id}",
                entity="outsource_order",
                entity_id=os.id,
                partner_ids=[os.partner_id],
            )
            out.append(f"출력소 {os.partner.name} 납기 {due:%m/%d}로 변경 알림")
        audit.record(db, "due_change", "outsource_order", os.id, summary=f"{os.code} {due}")
    return out


def ensure_outsource_orders(db: Session) -> int:
    n = 0
    for job in db.scalars(select(Job).where(Job.status.notin_(("closed", "cancelled")))).unique():
        n += len(create_outsource_orders(db, job))
    return n


def get_os(db: Session, os_id: int, partner_id: int | None = None) -> OutsourceOrder:
    os = db.get(OutsourceOrder, os_id)
    if os is None or (
        partner_id is not None and (os.partner_id != partner_id or os.status == "draft")
    ):
        raise NotFoundError("외주 발주를 찾을 수 없어요.")
    return os


def os_wo(db: Session, os: OutsourceOrder) -> WorkOrder:
    wo = db.get(WorkOrder, os.work_order_id)
    assert wo is not None
    return wo


def send_os(db: Session, os: OutsourceOrder) -> None:
    if os.status != "draft":
        raise BusinessError("작성 상태 외주 발주만 보낼 수 있어요.")
    wo = os_wo(db, os)
    if wo.process_code in (planning.PLATE, planning.PRINT):
        # 외부 출력·인쇄 발주 관문: 디자인 컨펌 (판배열은 확정된 판 구성 그대로, v1.4 3.9)
        job = db.get(Job, wo.job_id)
        assert job is not None
        gate = planning.design_gate(job)
        if gate:
            raise BusinessError(f"외주 발주를 보낼 수 없어요: {gate}")
    os.status, os.sent_at = "sent", clock.now()
    notify.notify(
        db,
        "os.new",
        f"새 외주 발주 {os.code}",
        body=f"{os_wo(db, os).process.name} {os.qty:,.0f}{os.unit_code}",
        link=f"/os/{os.id}",
        entity="outsource_order",
        entity_id=os.id,
        partner_ids=[os.partner_id],
    )
    audit.record(db, "send", "outsource_order", os.id, summary=os.code)


def _scope(os: OutsourceOrder, actor: Actor) -> None:
    if actor.partner_id is not None and actor.partner_id != os.partner_id:
        raise NotFoundError("외주 발주를 찾을 수 없어요.")


def _notify_buyer(db: Session, os: OutsourceOrder, title: str, body: str) -> None:
    ids = [os.created_by] if os.created_by else users_with_permission(db, "outsource.order")
    if ids:
        notify.notify(
            db,
            "os.reply",
            title,
            body=body,
            link=f"/outsource/orders/{os.id}",
            entity="outsource_order",
            entity_id=os.id,
            user_ids=ids,
        )


def os_reply(
    db: Session,
    os: OutsourceOrder,
    actor: Actor,
    kind: str,
    *,
    start: date | None = None,
    finish: date | None = None,
    reason: str | None = None,
) -> None:
    """외주사 회신: 수락(작업 일정) / 조정 요청 / 거절 / 일정 변경(사유 필수). 날짜는 즉시 반영."""
    _scope(os, actor)
    if os.status in ("draft", "done", "cancelled"):
        raise BusinessError("회신할 수 있는 외주 발주가 아니에요.")
    if kind in ("accept", "change"):
        if not (start and finish) or finish < start:
            raise BusinessError("착수·완료 예정일을 넣어 주세요.")
        if kind == "change" and not reason:
            raise BusinessError("일정 변경 사유를 넣어 주세요.")
        old = os.finish_plan
        os.start_plan, os.finish_plan = start, finish
        os.status = "accepted"
        if kind == "change":
            _notify_buyer(
                db,
                os,
                f"외주 일정 변경 {os.code}",
                f"완료 {old:%m/%d} → {finish:%m/%d}: {reason}" if old else f"{reason}",
            )
    elif kind in ("adjust", "reject"):
        if not reason:
            raise BusinessError("사유를 넣어 주세요.")
        os.status = kind if kind == "adjust" else "rejected"
        _notify_buyer(db, os, f"외주 {rules.OS_STATUS[os.status]} {os.code}", reason)
    else:
        raise BusinessError("알 수 없는 회신이에요.")
    os.reply_reason = reason or os.reply_reason
    audit.record(
        db,
        kind,
        "outsource_order",
        os.id,
        summary=f"{os.code} {start or ''}~{finish or ''} {reason or ''}".strip()
        + (" (대리)" if actor.is_proxy else ""),
    )


def mark_os_viewed(os: OutsourceOrder) -> None:
    if os.viewed_at is None and os.status != "draft":
        os.viewed_at = clock.now()


# ================================================================ Lot 이동 (사급·출고·수령 확인)


def _lot(db: Session, wo: WorkOrder) -> tuple[Job, PieceLot | None]:
    return job_of(db, wo), piece_of(db, wo)


def ship(
    db: Session,
    wo: WorkOrder,
    actor: Actor,
    *,
    qty: Decimal | None = None,
    to: str | None = None,
    note: str | None = None,
) -> LotMove:
    """재공 보내기. wo = 다음에 할 작업지시(사급 출고) 또는 방금 끝낸 외주 작업지시(외주 출고).

    - 사내 → 외주처: 다음 작업지시가 외주면 그 외주처로 (사급 출고)
    - 외주처 → 다음: 다음 공정이 외주면 그 외주처로 직송, 사내면 사내 반입
    """
    job, piece = _lot(db, wo)
    src = holder(db, wo)
    if actor.partner_id is not None and actor.partner_id != src:
        raise NotFoundError("재공을 찾을 수 없어요.")
    if open_move(db, job, piece) is not None:
        raise BusinessError("이미 출고한 재공이 수령 확인을 기다리고 있어요.")
    if src is None:  # 사내에서 사급 출고: wo는 받을 외주 작업지시
        if not wo.is_outsourced or wo.status != "waiting":
            raise BusinessError("사급 출고는 아직 시작 전인 외주 공정으로만 해요.")
        target, to_kind, os = wo, "partner", os_of(db, wo)
        if os is None or os.status not in ("sent", "accepted"):
            raise BusinessError("외주 발주를 먼저 보내 주세요.")
    elif piece is not None and wo.status == "waiting" and _first_of_piece(db, wo):
        # 외주처 Split 직후 개체 Lot: wo는 그 Lot의 다음 작업지시 (사내 포장 등)
        target = wo
        if to == "inhouse" or not target.is_outsourced:
            to_kind, os = "inhouse", None
        elif target.partner_id == src:
            raise BusinessError("다음 공정도 같은 외주처예요. 보내지 않고 이어서 작업해요.")
        else:
            to_kind, os = "partner", os_of(db, target)
    else:  # 외주처에서 출고: wo는 끝낸 외주 작업지시
        if wo.status != "done" or wo.partner_id != src:
            raise BusinessError("작업 실적을 넣은 뒤에 출고해요.")
        target = next_wo(db, wo)
        if to == "inhouse" or target is None or not target.is_outsourced:
            to_kind, os = "inhouse", None
        else:
            to_kind, os = "partner", os_of(db, target)
    amount = qty if qty is not None else (piece.qty if piece else (job.wip_qty or ZERO))
    if amount <= 0:
        raise BusinessError("보낼 수량이 없어요.")
    to_partner = target.partner_id if (to_kind == "partner" and target) else None
    move = LotMove(
        job_id=job.id,
        piece_lot_id=piece.id if piece else None,
        outsource_order_id=os.id if os else None,
        from_partner_id=src,
        to_kind=to_kind,
        to_partner_id=to_partner,
        qty=amount,
        unit_code="EA" if piece else "SHT",
        shipped_at=clock.now(),
        status="shipped",
        is_proxy=actor.is_proxy,
        note=note,
    )
    db.add(move)
    db.flush()
    lot_code = piece.code if piece else job.code
    if to_partner:
        notify.notify(
            db,
            "move.incoming",
            f"수령 확인 요청 {lot_code}",
            body=f"{amount:,.0f}{move.unit_code} 출고됨",
            link=f"/os/{os.id}" if os else "/os",
            entity="lot_move",
            entity_id=move.id,
            partner_ids=[to_partner],
        )
    else:
        ids = users_with_permission(db, "mes.move.receive")
        if ids:
            notify.notify(
                db,
                "move.incoming",
                f"사내 반입 예정 {lot_code}",
                body=f"{amount:,.0f}{move.unit_code}",
                link="/mes/moves",
                entity="lot_move",
                entity_id=move.id,
                user_ids=ids,
            )
    audit.record(
        db,
        "ship",
        "lot_move",
        move.id,
        summary=f"{lot_code} {amount:,.0f} → {rules.TO_KIND[to_kind]}"
        + (f" {move.to_partner.name}" if move.to_partner else ""),
    )
    return move


def _first_of_piece(db: Session, wo: WorkOrder) -> bool:
    """개체 Lot의 첫 작업지시인가 (앞에 취소 안 된 개체 공정이 없다)."""
    return not any(
        w.routing_seq < wo.routing_seq and w.status != "cancelled" for w in chain(db, wo)
    )


def receive_move(
    db: Session,
    move: LotMove,
    actor: Actor,
    received_qty: Decimal,
    diff_reason: str | None,
    photo_file_id: int | None = None,
) -> None:
    """받는 쪽 수령 확인 → 재공 위치 이동. 수량이 다르면 사유(사진 선택)와 함께 차이 처리
    목록 (17.5)."""
    if move.status != "shipped":
        raise BusinessError("수령 확인할 출고가 아니에요.")
    if move.to_kind == "partner":
        if actor.partner_id is not None and actor.partner_id != move.to_partner_id:
            raise NotFoundError("출고를 찾을 수 없어요.")
        if actor.partner_id is None and not actor.is_proxy:
            raise BusinessError("외주처 수령 확인은 외주사가 포털에서 해요 (또는 대리 입력).")
    elif actor.partner_id is not None:
        raise NotFoundError("출고를 찾을 수 없어요.")
    if received_qty < 0:
        raise BusinessError("수량을 확인해 주세요.")
    diff = received_qty != move.qty
    if diff and not diff_reason:
        raise BusinessError(f"보낸 수량({move.qty:,.0f})과 달라요. 차이 사유를 넣어 주세요.")
    move.status = "diff" if diff else "received"
    move.received_qty, move.received_at = received_qty, clock.now()
    move.received_by, move.diff_reason = actor.user_id, diff_reason
    move.photo_file_id = photo_file_id
    job = db.get(Job, move.job_id)
    assert job is not None
    if move.piece_lot_id:
        piece = db.get(PieceLot, move.piece_lot_id)
        assert piece is not None
        piece.holder_partner_id, piece.qty = move.to_partner_id, received_qty
    else:
        job.wip_partner_id, job.wip_qty = move.to_partner_id, received_qty
    if diff:
        ids = users_with_permission(db, "mes.move.receive")
        if ids:
            notify.notify(
                db,
                "move.diff",
                f"수령 수량 차이 {job.code}",
                body=f"보냄 {move.qty:,.0f} / 받음 {received_qty:,.0f}: {diff_reason}",
                link="/mes/moves",
                entity="lot_move",
                entity_id=move.id,
                user_ids=ids,
            )
    audit.record(
        db,
        "receive",
        "lot_move",
        move.id,
        summary=f"{job.code} {received_qty:,.0f} 수령"
        + (f" (차이: {diff_reason})" if diff else ""),
    )


def moves(db: Session, *, to_partner: int | None = None, inhouse: bool = False, open_only=True):
    stmt = select(LotMove)
    if inhouse:
        stmt = stmt.where(LotMove.to_kind == "inhouse")
    if to_partner is not None:
        stmt = stmt.where(LotMove.to_partner_id == to_partner)
    if open_only:
        stmt = stmt.where(LotMove.status == "shipped")
    return list(db.scalars(stmt.order_by(LotMove.id.desc()).limit(200)).unique())


def diff_moves(db: Session) -> list[LotMove]:
    return list(
        db.scalars(select(LotMove).where(LotMove.status == "diff").order_by(LotMove.id)).unique()
    )


# ================================================================ 포털 오늘 할 일 (외주사)


@dataclass
class OsToday:
    to_reply: list[OutsourceOrder]
    to_receive: list[LotMove]
    to_work: list[OutsourceOrder]
    to_ship: list[OutsourceOrder]
    to_receive_material: list[Delivery]  # 공급사 직납 원지·원단 (14.5)


def portal_os(db: Session, partner_id: int, *, open_only: bool = False) -> list[OutsourceOrder]:
    stmt = select(OutsourceOrder).where(
        OutsourceOrder.partner_id == partner_id, OutsourceOrder.status != "draft"
    )
    if open_only:  # 실적을 넣어 완료여도 출고 전이면 아직 할 일이 있다
        stmt = stmt.where(OutsourceOrder.status.notin_(("cancelled", "rejected")))
    rows = list(db.scalars(stmt.order_by(OutsourceOrder.id.desc()).limit(100)).unique())
    if open_only:
        rows = [o for o in rows if o.status != "done" or os_stage(db, o) in ("ship", "deliver")]
    return rows


def os_stage(db: Session, os: OutsourceOrder) -> str:
    """외주사 화면 단계: reply / receive / work / ship / deliver(고객 직납) / done."""
    wo = os_wo(db, os)
    job, piece = _lot(db, wo)
    if os.status in ("sent", "adjust"):
        return "reply"
    if wo.status == "done":
        if is_split(wo):
            return _split_stage(db, job, os.partner_id)
        mv = open_move(db, job, piece)
        if holder(db, wo) == os.partner_id and mv is None:
            return "ship"
        return "done"
    if holder(db, wo) == os.partner_id:
        return "work"
    mv = open_move(db, job, piece)
    if mv is not None and mv.to_partner_id == os.partner_id:
        return "receive"
    return "wait"


def held_pieces(db: Session, job: Job, partner_id: int) -> list[PieceLot]:
    """외주처 Split 뒤 그 외주처에 있는 개체 Lot (출고·직납할 것)."""
    return list(
        db.scalars(
            select(PieceLot)
            .where(PieceLot.job_id == job.id, PieceLot.holder_partner_id == partner_id)
            .order_by(PieceLot.id)
        )
    )


def to_ship_wo(db: Session, piece: PieceLot) -> WorkOrder | None:
    """외주처에 있는 공정 중 개체 Lot의 다음 작업지시 (출고 대상). 보낸 게 있으면 None."""
    job = db.get(Job, piece.job_id)
    assert job is not None
    if piece.status != "wip" or open_move(db, job, piece) is not None:
        return None
    return next(
        (w for w in job.work_orders if w.piece_lot_id == piece.id and w.status == "waiting"),
        None,
    )


def held_stock(db: Session, job: Job, partner_id: int) -> list[StockLot]:
    """외주처에 있는 완제품 재고 (Split 후 공정 없음 → 고객 직납 대상)."""
    codes = [p.code for p in held_pieces(db, job, partner_id) if p.status != "wip"]
    if not codes:
        return []
    return list(
        db.scalars(
            select(StockLot).where(
                StockLot.lot_no.in_(codes),
                StockLot.holder_partner_id == partner_id,
                StockLot.qty > 0,
            )
        )
    )


def _split_stage(db: Session, job: Job, partner_id: int) -> str:
    pieces = held_pieces(db, job, partner_id)
    if any(to_ship_wo(db, p) is not None for p in pieces):
        return "ship"
    if held_stock(db, job, partner_id):
        return "deliver"
    return "done"


def portal_os_today(db: Session, partner_id: int) -> OsToday:
    oss = portal_os(db, partner_id, open_only=True)
    stage = {os.id: os_stage(db, os) for os in oss}
    return OsToday(
        to_reply=[o for o in oss if stage[o.id] == "reply"],
        to_receive=moves(db, to_partner=partner_id),
        to_work=[o for o in oss if stage[o.id] == "work"],
        to_ship=[o for o in oss if stage[o.id] in ("ship", "deliver")],
        to_receive_material=material.direct_receipts(db, partner_id),
    )


def cancel_outsourcing(db: Session, job: Job) -> list[str]:
    """Job 취소 → 끝나지 않은 외주 발주 취소. 이미 보낸 발주면 외주사에 알린다."""
    out = []
    for wo in job.work_orders:
        os = os_of(db, wo)
        if os is None or os.status in ("done", "cancelled"):
            continue
        sent = os.status != "draft"
        os.status = "cancelled"
        if sent:
            notify.notify(
                db,
                "os.cancel",
                f"외주 발주 취소 {os.code}",
                body="발주서 취소로 작업이 취소됐어요.",
                link=f"/os/{os.id}",
                entity="outsource_order",
                entity_id=os.id,
                partner_ids=[os.partner_id],
            )
            out.append(f"외주 발주 {os.code} 취소 ({os.partner.name}에 알림)")
        audit.record(db, "cancel", "outsource_order", os.id, summary=os.code)
    return out


def finish_os(db: Session, wo: WorkOrder) -> None:
    """외주 실적이 들어오면 외주 발주 완료."""
    os = os_of(db, wo)
    if os is not None and os.status not in ("cancelled",):
        os.status = "done"
