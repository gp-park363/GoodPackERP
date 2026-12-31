"""MRP·발주·회신·입고·편성 가능일 (설계서 14장, 17.3·17.5, 개발 계획 M3).

- 소요량은 발주서 확정(Job 생성) 시점에 확정한다 (14.1). 가소요(선발주)는 두지 않는다.
- 회신·확약·일정 변경·출하 통지는 포털(공급사)과 내부 대리 입력이 같은 함수를 쓴다.
  포털에서 부를 때는 partner_id로 범위를 강제한다 (다른 협력사 거래는 '없음'으로 보인다).
- 날짜(확약 입고일)는 공급사 입력 즉시 반영하고 이력과 알림을 남긴다.
  조정·거절은 구매 담당이 확인한다 (17.5).
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.calc import ceil_int
from app.core import audit, clock, notify, numbering, setting
from app.core.auth.service import users_with_permission
from app.core.errors import BusinessError, NotFoundError
from app.domain.costing import period
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item, MaterialPrice, Partner, ProductComponent
from app.domain.masterdata.sheet_size import NO_SIZE, SHEET_CATEGORIES, SheetSize
from app.domain.material import rules
from app.domain.material.models import (
    Delivery,
    PoReply,
    PurchaseOrder,
    PurchaseOrderLine,
    Requirement,
    StockLot,
)
from app.domain.production.models import JOB_ENDED, Job, WorkOrder
from app.domain.sales.models import SalesOrder, SalesOrderLine

ZERO = Decimal(0)
# 확약일이 바뀐 Job 목록을 받는 훅 (M4 인쇄 계획이 등록한다)
SCHEDULE_CHANGE_HOOKS: list[Callable[[Session, list[Job]], object]] = []


@dataclass(frozen=True)
class Actor:
    """회신한 사람: 포털 협력사 사용자 또는 대리 입력한 우리 담당자."""

    user_id: int | None
    partner_id: int | None = None  # 포털이면 협력사 ID (범위 강제)
    method: str = "portal"
    is_proxy: bool = False


# ================================================================ 재고·단가


def _same_size(model: type[StockLot] | type[Requirement], size: SheetSize | None) -> list[Any]:
    """규격 조건: 원지·원단은 장·폭이 모두 같아야 같은 재고. None이면 규격을 나누지 않는 품목."""
    if size is None:
        return []
    return [
        model.sheet_length.is_not_distinct_from(size.length),
        model.sheet_width.is_not_distinct_from(size.width),
    ]


def require_size(item: Item, size: SheetSize | None) -> SheetSize:
    """원지·원단은 규격이 꼭 있어야 하고, 그 밖의 품목은 규격을 남기지 않는다 (12/20)."""
    if item.category not in SHEET_CATEGORIES:
        return NO_SIZE
    if not size:
        raise BusinessError(
            f"{item.code}의 규격(장·폭)을 넣어 주세요.",
            "원지·원단은 코드와 장·폭으로 발주하고 재고를 관리해요.",
        )
    return size


def coded(row: PurchaseOrderLine | Requirement) -> str:
    """이력·안내용 "코드 장×폭" (규격이 없는 품목은 코드만)."""
    return f"{row.item.code} {row.size_text}".strip()


def named(row: PurchaseOrderLine | Requirement) -> str:
    return f"{row.item.name} {row.size_text}".strip()


def on_hand(db: Session, item_id: int, size: SheetSize | None = None) -> Decimal:
    return (
        db.scalar(
            select(func.sum(StockLot.qty)).where(
                StockLot.item_id == item_id, *_same_size(StockLot, size)
            )
        )
        or ZERO
    )


def _lots_by_customer(
    db: Session, item_id: int, size: SheetSize | None
) -> dict[int | None, Decimal]:
    rows = db.execute(
        select(StockLot.customer_id, func.sum(StockLot.qty))
        .where(StockLot.item_id == item_id, *_same_size(StockLot, size))
        .group_by(StockLot.customer_id)
    )
    return {c: q or ZERO for c, q in rows}


def _alloc_by_customer(db: Session, item_id: int, size: SheetSize | None) -> dict[int, Decimal]:
    rows = db.execute(
        select(SalesOrder.customer_id, func.sum(Requirement.allocated_qty))
        .join(SalesOrder, Requirement.order_id == SalesOrder.id)
        .outerjoin(Job, Requirement.job_id == Job.id)
        .where(
            Requirement.item_id == item_id,
            *_same_size(Requirement, size),
            (Job.status.notin_(JOB_ENDED)) | (Requirement.job_id.is_(None)),
        )
        .group_by(SalesOrder.customer_id)
    )
    return {c: q or ZERO for c, q in rows}


def available(
    db: Session, item_id: int, customer_id: int | None = None, size: SheetSize | None = None
) -> Decimal:
    """가용 재고. 고객 전용 재고(선발주 남은 원지)는 그 고객만 쓴다 (v1.4 3.10).
    다른 고객의 충당은 그 고객 전용 재고를 먼저 쓰고 모자란 만큼 일반 재고를 쓴 것으로 본다.
    원지·원단은 size가 꼭 필요하다: 다른 규격 재고는 (더 커도) 충당에 쓰지 않는다 (12/20)."""
    lots = _lots_by_customer(db, item_id, size)
    allocs = _alloc_by_customer(db, item_id, size)
    general = lots.get(None, ZERO)
    for c, a in allocs.items():
        if c != customer_id:
            general -= max(a - lots.get(c, ZERO), ZERO)
    own = lots.get(customer_id, ZERO) if customer_id is not None else ZERO
    mine = allocs.get(customer_id, ZERO) if customer_id is not None else ZERO
    return max(own + max(general, ZERO) - mine, ZERO)


def customer_stock(db: Session, customer_id: int) -> list[tuple[Item, SheetSize, Decimal]]:
    """고객 전용 재고 중 아직 그 발주서가 충당하지 않은 수량 ("사용 가능한 재고 N매").
    품목·규격마다 한 줄."""
    out = []
    for item_id, length, width in db.execute(
        select(StockLot.item_id, StockLot.sheet_length, StockLot.sheet_width)
        .where(StockLot.customer_id == customer_id, StockLot.qty > 0)
        .distinct()
    ):
        size = SheetSize(length, width)
        own = _lots_by_customer(db, item_id, size).get(customer_id, ZERO)
        free = own - _alloc_by_customer(db, item_id, size).get(customer_id, ZERO)
        if free > 0:
            item = db.get(Item, item_id)
            assert item is not None
            out.append((item, size, free))
    return sorted(out, key=lambda r: (r[0].code, r[1].text))


def supplier_price(
    db: Session, item: Item, partner_id: int | None = None, size: SheetSize | None = None
) -> tuple[int, Decimal] | None:
    """기본 공급사와 기준 단위당 단가. partner_id를 주면 그 공급사 단가만.

    원지·원단 = 표준 단가를 이 규격 매당으로 (싼 공급사 먼저, 견적·선발주와 같은 기준, 12/20).
    그 밖 = 자재 구매 단가의 현재 단가 (J42)."""
    if item.category in SHEET_CATEGORIES:
        opts = md.sheet_price_options(db, item, size or NO_SIZE)
        opt = next((o for o in opts if partner_id in (None, o.partner.id)), None)
        return (opt.partner.id, opt.per_sheet) if opt else None
    stmt = select(MaterialPrice).where(
        MaterialPrice.item_id == item.id, MaterialPrice.is_active.is_(True)
    )
    if partner_id is not None:
        stmt = stmt.where(MaterialPrice.partner_id == partner_id)
    p = db.scalars(
        stmt.order_by(MaterialPrice.valid_from.desc().nulls_last(), MaterialPrice.id.desc())
    ).first()
    return (p.partner_id, p.unit_price) if p else None


# ================================================================ MRP (14.1·14.2)


def _req(
    db: Session,
    order: SalesOrder,
    job: Job | None,
    item: Item,
    kind: str,
    gross: Decimal,
    need: date | None,
    *,
    size: SheetSize | None = None,
    action: str | None = None,
    note: str | None = None,
) -> Requirement:
    size = require_size(item, size)
    alloc = (
        ZERO
        if action in ("same_sheet", "make")
        else min(gross, available(db, item.id, order.customer_id, size))
    )
    net = gross - alloc
    # 판재도 발주서별 소요: 재고 먼저 충당하고 모자란 만큼만 발주 (v1.4 3.10)
    if action is None and net <= 0:
        action = "stock"
    elif action is None:
        action = "purchase" if supplier_price(db, item, size=size) else "none"
    r = Requirement(
        job_id=job.id if job else None,
        order_id=order.id,
        item_id=item.id,
        sheet_length=size.length,
        sheet_width=size.width,
        kind=kind,
        gross_qty=gross,
        allocated_qty=alloc,
        net_qty=net,
        unit_code=item.base_unit,
        need_date=need,
        action=action,
        note=note,
    )
    db.add(r)
    return r


def need_date(db: Session, due: date | None) -> date | None:
    """요청 입고일 = 납기 − 생산 리드타임 (14.3)."""
    lead = setting.get(db, setting.PRODUCTION_LEAD_DAYS)
    return due - timedelta(days=lead) if due else None


def plate_wo(job: Job) -> WorkOrder | None:
    return next(
        (
            w
            for w in job.work_orders
            if w.process_code == md_rules.PLATE_PROCESS and w.piece_lot_id is None
        ),
        None,
    )


def plate_requirements(
    db: Session,
    order: SalesOrder,
    job: Job,
    plates: int,
    need: date | None,
    note: str | None = None,
) -> list[Requirement]:
    """판재 소요 = 판 수 × 판형(출력 세부 공정)별 사용 판재. 정한 판재가 없거나 외부 출력이면
    잡지 않는다 (12/31). Job당 한 번 잡고, 다시 출력은 추가로 잡는다."""
    wo = plate_wo(job)
    if plates <= 0 or wo is None or wo.is_outsourced:
        return []
    out = []
    for pm in md.plate_materials(db, wo.process_detail_id):
        item = db.get(Item, pm.item_id)
        assert item is not None
        out.append(_req(db, order, job, item, "plate", pm.qty_per_unit * plates, need, note=note))
    return out


def add_plate_requirement(db: Session, job: Job, plates: int, note: str) -> list[Requirement]:
    """다시 출력: 다시 만드는 판만큼 판재 소요를 더한다 (재고 먼저, 모자라면 발주 초안)."""
    reqs = plate_requirements(db, job.order, job, plates, clock.today(), note)
    db.flush()
    draft_purchase_orders(db, reqs)
    return reqs


def replan_plates(db: Session, job: Job) -> list[str]:
    """판형이나 출력하는 곳(사내·외부)이 바뀌면 판재 소요를 다시 잡는다. 초안 발주 라인은 지우고,
    이미 보낸 발주는 구매 담당에게 알린다 (공급사가 준비했을 수 있어 자동 취소하지 않음)."""
    msgs: list[str] = []
    old = list(
        db.scalars(
            select(Requirement).where(Requirement.job_id == job.id, Requirement.kind == "plate")
        )
    )
    need = next((r.need_date for r in old), None) or need_date(db, job.due_date)
    for r in old:
        if r.po_line_id is not None:
            line = db.get(PurchaseOrderLine, r.po_line_id)
            po = db.get(PurchaseOrder, line.po_id) if line else None
            r.po_line_id = None
            db.flush()
            if po is not None and line is not None:
                if po.status == "draft":
                    po.lines.remove(line)
                    db.flush()
                    if not po.lines:
                        db.delete(po)
                else:
                    _notify_buyer(
                        db,
                        po,
                        "po.plate",
                        f"{po.code} 확인 필요: {job.code} 판재 변경",
                        f"{line.item.code} 판재가 더 필요 없을 수 있어요. "
                        "취소·재고 입고를 정해 주세요.",
                    )
                    msgs.append(f"발주 {po.code} 확인 필요 (구매 담당에게 알림)")
        db.delete(r)
    db.flush()
    reqs = plate_requirements(db, job.order, job, job.plates, need)
    db.flush()
    draft_purchase_orders(db, reqs)
    return msgs


def plan_materials(
    db: Session,
    order: SalesOrder,
    jobs: Sequence[Job],
    covered: Mapping[tuple[int, int], Decimal] | None = None,
    lines: Sequence[SalesOrderLine] | None = None,
) -> list[Requirement]:
    """생산 확정 시 소요량 계산 → 재고 충당 → 공급사별 발주서 초안.
    covered: 선발주로 이미 채운 (Job, 품목) 수량 (v1.4 3.10). 모자란 만큼만 새로 잡는다.
    lines: 이번에 생산 확정한 라인 (없으면 발주서 전체). 구성품 속지는 이 안에서만 잡는다."""
    covered = covered or {}
    scope = list(lines) if lines is not None else list(order.lines)

    def _need_date(due: date | None) -> date | None:
        return need_date(db, due)

    reqs: list[Requirement] = []
    for job in jobs:
        need = _need_date(job.due_date)
        lay = job.layout
        # 시트 자재 = Job 투입 시트 (합지면 원지·원단 둘 다), 규격은 자재마다 (12/20)
        for sheet_id, size in lay.sheets:
            sheet = db.get(Item, sheet_id)
            assert sheet is not None
            gross = Decimal(job.input_sheets) - covered.get((job.id, sheet_id), ZERO)
            if gross > 0:
                reqs.append(_req(db, order, job, sheet, "sheet", gross, need, size=size))
        # 판재 = 계획 판 수 × 판형별 사용 판재
        reqs += plate_requirements(db, order, job, job.plates, need)
        # 부속품(패드 등, 발주서 수량 기준): 구성품에서. 잉크·접착제 등 공정 원료는
        # 재고로 두지 않고 원료비로만 계산한다 (v1.4 3.4)
        totals: dict[tuple[int, str], Decimal] = {}
        for ji in job.items:
            for b in db.scalars(
                select(ProductComponent).where(ProductComponent.parent_item_id == ji.item_id)
            ):
                if b.child.category != "A":
                    continue  # 속지·인서트는 발주서 종속 라인으로 (아래)
                key = (b.child_item_id, "accessory")
                totals[key] = totals.get(key, ZERO) + b.qty * ji.required_qty
        for (item_id, kind), qty in totals.items():
            item = db.get(Item, item_id)
            assert item is not None
            reqs.append(_req(db, order, job, item, kind, qty, need))
    # 구성품(속지): 같은 판은 Job이 만든다. 구매·별도 생산만 여기서 (14.2 ①→③)
    due = min((j.due_date for j in jobs if j.due_date), default=order.due_date)
    for ln in scope:
        if ln.demand_kind != "bom" or ln.status == "cancelled" or ln.supply == "same_sheet":
            continue
        if ln.supply == "make":
            reqs.append(_make_req(db, order, jobs, ln, _need_date(due)))
        else:
            reqs.append(_req(db, order, None, ln.item, "component", ln.qty, _need_date(due)))
    db.flush()
    draft_purchase_orders(db, reqs)
    return reqs


def component_stock(db: Session, order: SalesOrder, line: SalesOrderLine) -> Decimal:
    """별도 생산 속지의 가용 재고 (발주서 확정 검증이 Job 수량을 줄이는 데 쓴다, 14.2 ①)."""
    own = db.scalar(  # 이 발주서가 이미 충당한 수량은 다시 검증할 때 되돌려 본다
        select(func.sum(Requirement.allocated_qty)).where(
            Requirement.order_id == order.id, Requirement.item_id == line.item_id
        )
    )
    return available(db, line.item_id, order.customer_id) + (own or ZERO)


def _make_req(
    db: Session, order: SalesOrder, jobs: Sequence[Job], line: SalesOrderLine, need: date | None
) -> Requirement:
    """별도 생산 속지: 재고로 채운 만큼은 충당, 나머지는 그 속지의 단독 Job이 만든다 (9.1 ③)."""
    ji = next((ji for j in jobs for ji in j.items if ji.order_line_id == line.id), None)
    job = next((j for j in jobs if ji in j.items), None) if ji else None
    made = Decimal(ji.required_qty) if ji else ZERO
    alloc = max(line.qty - made, ZERO)
    r = Requirement(
        job_id=job.id if job else None,
        order_id=order.id,
        item_id=line.item_id,
        kind="component",
        gross_qty=line.qty,
        allocated_qty=alloc,
        net_qty=made,
        unit_code=line.item.base_unit,
        need_date=need,
        action="make" if made else "stock",
        note=f"별도 Job {job.code}" if job else "재고로 모두 충당",
    )
    db.add(r)
    return r


def consuming_wo(job: Job, item_id: int) -> WorkOrder | None:
    """시트 자재를 쓰는 작업지시: 원단(합지 라이너)은 합지, 그 밖은 첫 시트 공정 (출력 제외)."""
    live = [w for w in job.work_orders if w.status != "cancelled" and w.piece_lot_id is None]
    if item_id == job.layout.liner_item_id:
        return next((w for w in live if w.process_code == "OP04"), None)
    return next((w for w in live if w.process_code != "OP00"), None)


def direct_partner(db: Session, r: Requirement) -> int | None:
    """원지·원단 직납 외주처: 그 자재를 쓰는 공정이 외주면 그 외주처 (2.1, 14.3)."""
    if r.kind != "sheet" or r.job_id is None or r.preorder:
        return None
    if not setting.get(db, setting.DIRECT_TO_OUTSOURCER):
        return None
    job = db.get(Job, r.job_id)
    wo = consuming_wo(job, r.item_id) if job else None
    return wo.partner_id if wo is not None and wo.is_outsourced else None


def ship_to_text(partner: Partner | None) -> str:
    if partner is None:
        return "본사 자재창고"
    return f"외주처 직납: {partner.name}" + (f" ({partner.address})" if partner.address else "")


def _quote_supplier_price(db: Session, r: Requirement) -> tuple[int, Decimal] | None:
    """원지·원단: 발주서의 견적에서 영업이 적용한 공급사·단가 (선발주와 같은 기준, 12/21).

    견적 줄에는 공급사를 두지 않으므로 같은 규격 표준 단가 중 매당 단가가 같은 공급사로 본다.
    공급사를 알 수 없으면 None → 싼 표준 단가 (supplier_price)."""
    if r.item.category not in SHEET_CATEGORIES:
        return None
    from app.domain.material import preorder  # 순환 import: preorder가 이 모듈을 쓴다

    order = db.get(SalesOrder, r.order_id)
    if order is None or order.quote_id is None:
        return None
    bases = preorder.price_bases(db, order, r.item, r.size)
    b = bases[0] if bases else None
    if b is None or b.source != "견적 산출" or b.partner is None:
        return None
    return b.partner.id, b.price


def draft_purchase_orders(
    db: Session,
    reqs: Iterable[Requirement],
    chosen: dict[int, tuple[int, Decimal]] | None = None,
) -> list[PurchaseOrder]:
    """순소요를 공급사·입고지별로 묶어 발주서 초안 (구매 담당이 확인 후 발주).

    외주 인쇄처럼 자재를 쓰는 공정이 외주면 입고지 = 그 외주처 (직납, 14.3).
    chosen = {소요량 id: (공급사, 단가)}: 영업이 확정한 공급사·단가 (선발주, 12/16)."""
    # 구분마다 발주서를 나눈다: 원지·원단·구매 부속품은 영업, 부자재는 관리가 발주 (12/16, 12/24)
    from app.domain.material import manual

    by_partner: dict[tuple[int, int | None, str | None], list[tuple[Requirement, Decimal]]] = {}
    for r in reqs:
        if r.action != "purchase" or r.net_qty <= 0:
            continue
        sp = (
            (chosen or {}).get(r.id)
            or _quote_supplier_price(db, r)
            or supplier_price(db, r.item, size=r.size)
        )
        if sp is None:
            continue
        group = manual.group_of(r.item)
        by_partner.setdefault((sp[0], direct_partner(db, r), group), []).append((r, sp[1]))
    pos: list[PurchaseOrder] = []
    for (partner_id, to_partner, _group), rows in by_partner.items():
        po = PurchaseOrder(
            code=numbering.next_number(db, "purchase_order"),
            partner_id=partner_id,
            status="draft",
            ship_to=ship_to_text(db.get(Partner, to_partner) if to_partner else None),
            deliver_partner_id=to_partner,
        )
        db.add(po)
        db.flush()
        for i, (r, price) in enumerate(rows, start=1):
            line = PurchaseOrderLine(
                seq=i * 10,
                item_id=r.item_id,
                sheet_length=r.sheet_length,
                sheet_width=r.sheet_width,
                job_id=r.job_id,
                qty=r.net_qty,
                unit_code=r.unit_code,
                unit_price=price,
                required_date=r.need_date,
                status="draft",
            )
            po.lines.append(line)
            db.flush()
            r.po_line_id = line.id
        audit.record(db, "create", "purchase_order", po.id, summary=f"{po.code} (MRP 초안)")
        pos.append(po)
    return pos


# ================================================================ 발주 (14.3)


def reply_deadline(db: Session, sent: datetime) -> datetime:
    """회신 기한 = 발주일 + N일의 마감 시각 (미결 14, 기본 당일 18:00)."""
    days = setting.get(db, setting.REPLY_DEADLINE_DAYS)
    cutoff = time.fromisoformat(setting.get(db, setting.REPLY_CUTOFF_TIME))
    local = clock.to_local(sent).date() + timedelta(days=days)
    return datetime.combine(local, cutoff, tzinfo=clock.local_tz())


def send_po(db: Session, po: PurchaseOrder) -> None:
    if po.status != "draft":
        raise BusinessError("작성 상태 발주서만 발주할 수 있어요.")
    if not po.lines:
        raise BusinessError("발주 품목이 없어요.")
    po.status = "sent"
    po.order_date = clock.today()
    sent = clock.now()
    po.sent_at = sent
    due = reply_deadline(db, sent)
    po.reply_due_at = due
    for ln in po.lines:
        ln.status = "ordered"
    notify.notify(
        db,
        "po.new",
        f"새 발주 {po.code}",
        body=f"품목 {len(po.lines)}건. 회신 기한 {clock.to_local(due):%m/%d %H:%M}",
        link=f"/po/{po.id}",
        entity="purchase_order",
        entity_id=po.id,
        partner_ids=[po.partner_id],
    )
    audit.record(db, "send", "purchase_order", po.id, summary=po.code)


def update_po_line(db: Session, po: PurchaseOrder, line: PurchaseOrderLine, values: dict) -> None:
    if po.status != "draft":
        raise BusinessError(
            "발주한 뒤에는 수량·날짜를 바꿀 수 없어요.", "공급사 조정 요청으로 바꿔요."
        )
    for k in ("qty", "unit_price", "required_date", "note"):
        if k in values and values[k] is not None:
            setattr(line, k, values[k])
    if line.qty <= 0:
        raise BusinessError("수량은 0보다 커야 해요.")


def cancel_po(db: Session, po: PurchaseOrder, reason: str | None = None) -> None:
    if any(d.status == "received" for ln in po.lines for d in ln.deliveries):
        raise BusinessError("입고된 발주는 취소할 수 없어요.")
    was_sent = po.status == "sent"
    po.status = "cancelled"
    for ln in po.lines:
        ln.status = "cancelled"
    if was_sent:
        notify.notify(
            db,
            "po.cancelled",
            f"발주 취소 {po.code}",
            body=reason,
            link=f"/po/{po.id}",
            entity="purchase_order",
            entity_id=po.id,
            partner_ids=[po.partner_id],
        )
    audit.record(db, "cancel", "purchase_order", po.id, summary=f"{po.code} {reason or ''}")


def overdue(db: Session, now: datetime | None = None) -> list[PurchaseOrder]:
    """미회신 목록: 회신 기한이 지났는데 회신 대기 라인이 남은 발주 (14.3)."""
    now = now or clock.now()
    return [
        po
        for po in db.scalars(
            select(PurchaseOrder)
            .where(PurchaseOrder.status == "sent", PurchaseOrder.reply_due_at < now)
            .order_by(PurchaseOrder.reply_due_at)
        ).unique()
        if any(ln.status in rules.WAITING_REPLY for ln in po.lines)
    ]


# ================================================================ 회신·확약 (포털·대리 입력)


def get_po(db: Session, po_id: int, partner_id: int | None = None) -> PurchaseOrder:
    """partner_id를 주면(포털) 그 협력사의 발주한 건만. 아니면 없는 것처럼 404."""
    po = db.get(PurchaseOrder, po_id)
    if po is None or (
        partner_id is not None and (po.partner_id != partner_id or po.status == "draft")
    ):
        raise NotFoundError("발주를 찾을 수 없어요.")
    return po


def get_line(po: PurchaseOrder, line_id: int) -> PurchaseOrderLine:
    line = next((ln for ln in po.lines if ln.id == line_id), None)
    if line is None:
        raise NotFoundError("발주 품목을 찾을 수 없어요.")
    return line


def mark_viewed(db: Session, po: PurchaseOrder) -> None:
    """포털 열람 = 수신 (17.3). 처음 한 번만."""
    if po.viewed_at is None and po.status == "sent":
        po.viewed_at = clock.now()
        for ln in po.lines:
            if ln.status == "ordered":
                ln.status = "received"


def parse_schedule(form: Mapping[str, Any], rows: int = 4) -> list[tuple[Decimal, date]]:
    """화면의 납품 일정 칸(qty-1/date-1 …)을 (수량, 날짜) 목록으로. 빈 줄은 건너뛴다."""
    out: list[tuple[Decimal, date]] = []
    for i in range(1, rows + 1):
        q = str(form.get(f"qty-{i}") or "").replace(",", "").strip()
        d = str(form.get(f"date-{i}") or "").strip()
        if not q and not d:
            continue
        if not (q and d):
            raise BusinessError(f"{i}번째 일정에 수량과 날짜를 같이 넣어 주세요.")
        try:
            out.append((Decimal(q), date.fromisoformat(d)))
        except ArithmeticError, ValueError:
            raise BusinessError(f"{i}번째 일정의 수량이나 날짜 형식이 맞지 않아요.") from None
    return out


def _history(
    line: PurchaseOrderLine, actor: Actor, kind: str, summary: str, reason: str | None = None
) -> None:
    line.replies.append(
        PoReply(
            at=clock.now(),
            user_id=actor.user_id,
            method=actor.method,
            is_proxy=actor.is_proxy,
            kind=kind,
            summary=summary,
            reason=reason,
        )
    )


def _check_scope(po: PurchaseOrder, actor: Actor) -> None:
    if actor.partner_id is not None and actor.partner_id != po.partner_id:
        raise NotFoundError("발주를 찾을 수 없어요.")
    if po.status != "sent":
        raise BusinessError("발주 상태가 아니에요.")


def _schedule_text(rows: Iterable[tuple[Decimal, date]], unit: str) -> str:
    return ", ".join(f"{q:,f}".rstrip("0").rstrip(".") + f"{unit} {d:%m/%d}" for q, d in rows)


def _notify_buyer(db: Session, po: PurchaseOrder, kind: str, title: str, body: str) -> None:
    if po.created_by:
        notify.notify(
            db,
            kind,
            title,
            body=body,
            link=f"/purchase/orders/{po.id}",
            entity="purchase_order",
            entity_id=po.id,
            user_ids=[po.created_by],
        )


def notify_job_cancelled(db: Session, job: Job) -> list[str]:
    """Job 취소: 아직 안 끝난 Job 지정 발주 라인은 구매 담당이 취소·전용을 판단하게 알린다.

    발주 자체를 자동 취소하지는 않는다 (공급사가 이미 생산했을 수 있어서).
    """
    pos: dict[int, PurchaseOrder] = {}
    for ln in db.scalars(
        select(PurchaseOrderLine).where(
            PurchaseOrderLine.job_id == job.id,
            PurchaseOrderLine.status.not_in(("done", "cancelled", "rejected")),
        )
    ):
        po = db.get(PurchaseOrder, ln.po_id)
        if po is not None:
            pos[po.id] = po
    out = []
    for po in pos.values():
        _notify_buyer(
            db,
            po,
            "po.job_cancel",
            f"{po.code} 확인 필요: {job.code} 취소",
            "Job이 취소됐어요. 발주를 취소할지 재고로 받을지 정해 주세요.",
        )
        out.append(f"발주 {po.code} 확인 필요 (구매 담당에게 알림)")
    return out


def accept(
    db: Session,
    po: PurchaseOrder,
    line: PurchaseOrderLine,
    schedule: Sequence[tuple[Decimal, date]],
    actor: Actor,
) -> None:
    """수락 + 납품 일정 확약 (분할 가능). 수량 합이 발주 수량과 같아야 한다 (다르면 조정 요청)."""
    _check_scope(po, actor)
    if line.status not in ("ordered", "received", "confirmed"):
        raise BusinessError(f"'{rules.LINE_STATUS[line.status]}' 상태에서는 확약할 수 없어요.")
    rows = [(Decimal(q), d) for q, d in schedule if q and d]
    if not rows:
        raise BusinessError("납품 일정을 하나 이상 넣어 주세요.")
    if any(q <= 0 for q, _ in rows):
        raise BusinessError("수량은 0보다 커야 해요.")
    if sum(q for q, _ in rows) != line.qty:
        raise BusinessError(
            f"일정 수량 합이 발주 수량({line.qty:,f})과 달라요.".replace(".000", ""),
            "수량을 바꾸려면 '조정 요청'으로 보내 주세요.",
        )
    if any(d.status != "confirmed" for d in line.deliveries):
        raise BusinessError("출하·입고가 시작된 뒤에는 '일정 변경'으로 바꿔 주세요.")
    line.deliveries.clear()
    db.flush()
    for i, (q, d) in enumerate(sorted(rows, key=lambda r: r[1]), start=1):
        line.deliveries.append(
            Delivery(seq=i, qty=q, confirmed_date=d, first_confirmed_date=d, status="confirmed")
        )
    line.status = "confirmed"
    _history(line, actor, "accept", _schedule_text(rows, line.item.base_unit))
    db.flush()
    refresh_jobs_for(db, [line])


def request_adjust(
    db: Session,
    po: PurchaseOrder,
    line: PurchaseOrderLine,
    actor: Actor,
    *,
    qty: Decimal | None,
    on: date | None,
    reason: str | None,
) -> None:
    _check_scope(po, actor)
    if not reason:
        raise BusinessError("조정 사유를 넣어 주세요.")
    if qty is None and on is None:
        raise BusinessError("바꿀 수량이나 날짜를 넣어 주세요.")
    line.status = "adjust"
    line.adjust_qty, line.adjust_date, line.adjust_reason = qty, on, reason
    parts = ([f"수량 {qty:,f}".rstrip("0").rstrip(".")] if qty else []) + (
        [f"날짜 {on:%m/%d}"] if on else []
    )
    _history(line, actor, "adjust", " · ".join(parts), reason)
    _notify_buyer(db, po, "po.adjust", f"조정 요청 {po.code}", f"{named(line)}: {reason}")


def reject(
    db: Session, po: PurchaseOrder, line: PurchaseOrderLine, actor: Actor, reason: str | None
) -> None:
    _check_scope(po, actor)
    if not reason:
        raise BusinessError("거절 사유를 넣어 주세요.")
    if line.status not in ("ordered", "received", "adjust"):
        raise BusinessError("확약 뒤에는 거절할 수 없어요. 일정 변경으로 알려 주세요.")
    line.status = "rejected"
    _history(line, actor, "reject", "거절", reason)
    _notify_buyer(db, po, "po.reject", f"발주 거절 {po.code}", f"{named(line)}: {reason}")


def approve_adjust(db: Session, po: PurchaseOrder, line: PurchaseOrderLine, user_id: int | None):
    """구매 담당이 조정 요청을 받아들인다 → 조정 수량·날짜로 확약."""
    if line.status != "adjust":
        raise BusinessError("조정 요청 상태가 아니에요.")
    qty = line.adjust_qty or line.qty
    on = line.adjust_date or line.required_date or clock.today()
    line.qty = qty
    line.deliveries.clear()
    db.flush()
    line.deliveries.append(
        Delivery(seq=1, qty=qty, confirmed_date=on, first_confirmed_date=on, status="confirmed")
    )
    line.status = "confirmed"
    line.adjust_qty = line.adjust_date = None
    _history(
        line,
        Actor(user_id, method="portal"),
        "approve_adjust",
        _schedule_text([(qty, on)], line.item.base_unit),
    )
    db.flush()
    refresh_jobs_for(db, [line])


def change_schedule(
    db: Session,
    po: PurchaseOrder,
    line: PurchaseOrderLine,
    delivery: Delivery,
    new_date: date,
    reason: str | None,
    actor: Actor,
) -> list[str]:
    """일정 변경: 새 날짜 + 사유(필수). 즉시 반영 → Job 편성 가능일 갱신, 영향 있으면 알림."""
    _check_scope(po, actor)
    if not reason:
        raise BusinessError("일정 변경 사유를 넣어 주세요.")
    if delivery not in line.deliveries or delivery.status not in ("confirmed", "shipped"):
        raise BusinessError("바꿀 수 있는 납품 일정이 아니에요.")
    old = delivery.confirmed_date
    delivery.confirmed_date = new_date
    _history(line, actor, "change", f"{delivery.seq}차 {old:%m/%d} → {new_date:%m/%d}", reason)
    db.flush()
    affected = refresh_jobs_for(db, [line])
    for hook in SCHEDULE_CHANGE_HOOKS:  # M4: 영향받는 인쇄 계획 → 생산관리 알림 (11.5)
        hook(db, affected)
    late = [
        j.code for j in affected if j.expected_done and j.due_date and j.expected_done > j.due_date
    ]
    _notify_buyer(
        db,
        po,
        "po.schedule_change",
        f"납품 일정 변경 {po.code}",
        f"{named(line)} {old:%m/%d} → {new_date:%m/%d}: {reason}"
        + (f" (납기 위험: {', '.join(late)})" if late else ""),
    )
    return late


def ship_notice(
    db: Session,
    po: PurchaseOrder,
    line: PurchaseOrderLine,
    delivery: Delivery,
    actor: Actor,
    *,
    shipped_on: date,
    qty: Decimal,
    vehicle: str | None = None,
    supplier_lot: str | None = None,
) -> None:
    _check_scope(po, actor)
    if delivery not in line.deliveries or delivery.status != "confirmed":
        raise BusinessError("확약된 납품 일정에만 출하 통지를 할 수 있어요.")
    if qty <= 0:
        raise BusinessError("출하 수량은 0보다 커야 해요.")
    delivery.status = "shipped"
    delivery.shipped_on, delivery.ship_qty = shipped_on, qty
    delivery.vehicle, delivery.supplier_lot = vehicle, supplier_lot
    line.status = "shipped"
    _history(
        line,
        actor,
        "ship",
        f"{delivery.seq}차 {qty:,f}".rstrip("0").rstrip(".") + f" 출하 {shipped_on:%m/%d}",
    )


# ================================================================ 입고 (14.5)


def expected_receipts(db: Session) -> list[Delivery]:
    return list(
        db.scalars(
            select(Delivery)
            .join(PurchaseOrderLine)
            .join(PurchaseOrder)
            .where(PurchaseOrder.status == "sent", Delivery.status.in_(("confirmed", "shipped")))
            .order_by(Delivery.confirmed_date, Delivery.id)
        )
    )


def delivery_code(db: Session, d: Delivery) -> str:
    """납품 라벨 바코드 번호: 발주번호-라인-납품차수 (공급사 라벨 → 입고 스캔)."""
    line = db.get(PurchaseOrderLine, d.line_id)
    assert line is not None
    po = db.get(PurchaseOrder, line.po_id)
    assert po is not None
    return f"{po.code}-{line.seq}-{d.seq}"


def find_delivery(db: Session, code: str) -> Delivery | None:
    """스캔한 납품 라벨 번호로 납품 일정 찾기."""
    parts = code.strip().upper().rsplit("-", 2)
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
        return None
    return db.scalar(
        select(Delivery)
        .join(PurchaseOrderLine)
        .join(PurchaseOrder)
        .where(
            func.upper(PurchaseOrder.code) == parts[0],
            PurchaseOrderLine.seq == int(parts[1]),
            Delivery.seq == int(parts[2]),
        )
    )


def received_total(line: PurchaseOrderLine) -> Decimal:
    """발주 줄에 실제로 들어온 수량 (반려·취소 빼고)."""
    return sum((d.received_qty or ZERO for d in line.deliveries if d.status == "received"), ZERO)


def refresh_line_status(po: PurchaseOrder, line: PurchaseOrderLine) -> None:
    """입고·차이 처리 뒤 발주 줄·발주서 상태 (12/22).

    입고 완료 = 발주 수량만큼 들어왔거나, 차이를 '종료'해 더 받을 것이 없을 때.
    덜 들어왔고 처리 전이거나 일정 없이 나눠 받는 중이면 부분 입고."""
    if line.status in ("draft", "cancelled", "rejected", "adjust"):
        return
    got = received_total(line)
    pending = [d for d in line.deliveries if d.status in rules.PENDING_DELIVERY]
    opened = any(d.diff_action == "open" for d in line.deliveries)
    closed = any(d.diff_action == "closed" for d in line.deliveries)
    if got >= line.qty or (closed and not pending and not opened and got > 0):
        line.status = "done"
    elif got > 0:
        line.status = "partial"
    elif any(d.status == "shipped" for d in pending):
        line.status = "shipped"
    elif pending:
        line.status = "confirmed"
    if all(ln.status in ("done", "cancelled", "rejected") for ln in po.lines):
        po.status = "closed"
    elif po.status == "closed":
        po.status = "sent"  # 반려로 다시 받을 것이 생겼다


def receive(
    db: Session,
    delivery: Delivery,
    qty: Decimal,
    location_id: int | None,
    received_on: date | None = None,
    *,
    actor: Actor | None = None,
    diff_reason: str | None = None,
    reject_qty: Decimal | None = None,
    reject_reason: str | None = None,
    maker: str | None = None,
) -> StockLot:
    """입고: 자재 Lot 생성, 라인·발주 상태 갱신, Job 편성 가능일 갱신.

    입고 검사: 받은 수량 중 불합격(reject_qty)은 사유를 받아 Lot에서 빼고 구매 담당에게
    알린다. 합격 수량만 입고로 잡혀 라인이 덜 차면 재납품 일정을 잡는다 (통합 테스트 G1).

    외주처 직납이면 그 외주처가 포털에서 수령 확인한다(우리는 대리 입력만). Lot은 외주처
    보관 재고가 되고, 출하 통지 수량과 다르면 사유를 받아 구매 담당에게 알린다 (14.5, 17.5).
    원지·원단 Lot의 규격은 발주 줄의 장·폭을 그대로 쓴다. maker = 제조사 (선택, 기록만).
    """
    if delivery.status not in ("confirmed", "shipped"):
        raise BusinessError("입고할 수 있는 납품 일정이 아니에요.")
    if qty <= 0:
        raise BusinessError("입고 수량은 0보다 커야 해요.")
    line = db.get(PurchaseOrderLine, delivery.line_id)
    assert line is not None
    po = db.get(PurchaseOrder, line.po_id)
    assert po is not None
    to = po.deliver_partner_id
    if to is not None:
        if actor is not None and actor.partner_id is not None and actor.partner_id != to:
            raise NotFoundError("납품 일정을 찾을 수 없어요.")
        if actor is None or (actor.partner_id is None and not actor.is_proxy):
            raise BusinessError(
                "외주처 직납이에요. 외주처가 포털에서 수령 확인해요.",
                "전화로 받았으면 대리 입력으로요.",
            )
    elif actor is not None and actor.partner_id is not None:
        raise NotFoundError("납품 일정을 찾을 수 없어요.")
    sent = delivery.ship_qty or delivery.qty
    diff_reason = (diff_reason or "").strip() or None
    if to is not None and qty != sent and not diff_reason:
        raise BusinessError(f"보낸 수량({sent:,f})과 달라요. 차이 사유를 넣어 주세요.")
    reject = reject_qty or ZERO
    reject_reason = (reject_reason or "").strip() or None
    if reject < 0:
        raise BusinessError("불합격 수량은 0 이상이어야 해요.")
    if reject > 0 and not reject_reason:
        raise BusinessError("불합격 사유를 넣어 주세요.")
    if reject >= qty:
        raise BusinessError(
            "합격 수량이 없어요.",
            "전량 불합격이면 입고하지 말고 공급사에 반품·재납품 일정을 요청해 주세요.",
        )
    passed = qty - reject
    on = received_on or clock.today()
    period.ensure_open(db, on, "입고")
    size = require_size(line.item, line.size)
    delivery.status, delivery.received_qty, delivery.received_on = "received", passed, on
    delivery.diff_reason = diff_reason if qty != sent else None
    delivery.reject_qty = reject if reject > 0 else None
    delivery.reject_reason = reject_reason if reject > 0 else None
    lot = StockLot(
        lot_no=numbering.next_number(db, "lot", date=on),
        item_id=line.item_id,
        sheet_length=size.length,
        sheet_width=size.width,
        location_id=location_id,
        qty=passed,
        received_on=on,
        delivery_id=delivery.id,
        supplier_lot=delivery.supplier_lot,
        maker=(maker or "").strip() or None,
        unit_cost=line.unit_price,  # 기준 단위당 발주 단가
        holder_partner_id=to,  # 외주처 직납 = 외주처 보관 재고
    )
    pre = None
    if line.preorder_order_id is not None:  # 선발주 원지 = 그 고객 전용 재고 (v1.4 3.10)
        order = db.get(SalesOrder, line.preorder_order_id)
        lot.customer_id = order.customer_id if order else None
        pre = db.scalar(
            select(Requirement).where(Requirement.po_line_id == line.id, Requirement.preorder)
        )
    db.add(lot)
    db.flush()
    if pre is not None:
        write_off_leftover(db, pre)
    # 납품 일정 수량과 다르게 받으면 차이 처리 필요 (12/22: 종료·추가 요청·반려)
    delivery.diff_action = "open" if passed != delivery.qty else None
    refresh_line_status(po, line)
    db.flush()
    audit.record(
        db,
        "receive",
        "purchase_order",
        po.id,
        summary=f"{po.code} {coded(line)} {passed:,f} → {lot.lot_no}"
        + (f" (불합격 {reject:,f}: {reject_reason})" if reject > 0 else ""),
    )
    if to is not None:
        _after_direct_receipt(db, po, line, delivery, lot, sent)
    if reject > 0:
        _notify_receivers(
            db,
            po,
            "po.inspect_reject",
            f"입고 검사 불합격 {po.code}",
            f"{named(line)} 받음 {qty:,.0f} / 불합격 {reject:,.0f}: {reject_reason}. "
            "공급사 반품·재납품 일정을 잡아 주세요.",
        )
    refresh_jobs_for(db, [line])
    for hook in RECEIVED_HOOKS:
        hook(db, line, lot)
    return lot


# 입고 뒤 할 일 (영업: 구매 완제품 입고 → 발주서 라인 출하 가능, 변경 검토 3.2)
RECEIVED_HOOKS: list[Callable[[Session, PurchaseOrderLine, StockLot], object]] = []


def _after_direct_receipt(
    db: Session,
    po: PurchaseOrder,
    line: PurchaseOrderLine,
    delivery: Delivery,
    lot: StockLot,
    sent: Decimal,
) -> None:
    """직납 수령 뒤: Job 재공 위치 = 외주처 (그 외주처가 바로 작업), 수량 차이 알림."""
    job = db.get(Job, line.job_id) if line.job_id else None
    wo = consuming_wo(job, line.item_id) if job else None
    if (
        job is not None
        and wo is not None
        and wo.partner_id == po.deliver_partner_id
        and job.wip_qty is None
        and job.wip_partner_id is None
    ):
        job.wip_partner_id = po.deliver_partner_id
    if delivery.diff_reason:
        _notify_receivers(
            db,
            po,
            "po.receive_diff",
            f"직납 수령 수량 차이 {po.code}",
            f"{named(line)} 보냄 {sent:,.0f} / 받음 "
            f"{lot.qty + (delivery.reject_qty or ZERO):,.0f}: {delivery.diff_reason}",
        )


def _notify_receivers(db: Session, po: PurchaseOrder, kind: str, title: str, body: str) -> None:
    """구매 담당(입고 권한자 + 발주 작성자)에게 알림. 구분 입고 권한자도 (12/16)."""
    ids = set(users_with_permission(db, "purchase.receive"))
    cats = {ln.item.category for ln in po.lines}
    if cats & {"P", "S"}:
        ids |= set(users_with_permission(db, "purchase.sheet.receive", explicit=True))
    if "R" in cats:
        ids |= set(users_with_permission(db, "purchase.sub.receive", explicit=True))
    if "A" in cats:  # 구매 부속품 입고 = 생산관리 (12/24)
        ids |= set(users_with_permission(db, "purchase.acc.receive", explicit=True))
    if po.created_by:
        ids.add(po.created_by)
    if ids:
        notify.notify(
            db,
            kind,
            title,
            body=body,
            link=f"/purchase/orders/{po.id}",
            entity="purchase_order",
            entity_id=po.id,
            user_ids=sorted(ids),
        )


def direct_receipts(db: Session, partner_id: int) -> list[Delivery]:
    """외주처가 수령 확인할 공급사 직납 (확약·출하 통지된 납품 일정)."""
    return list(
        db.scalars(
            select(Delivery)
            .join(PurchaseOrderLine)
            .join(PurchaseOrder)
            .where(
                PurchaseOrder.deliver_partner_id == partner_id,
                PurchaseOrder.status == "sent",
                Delivery.status.in_(("confirmed", "shipped")),
            )
            .order_by(Delivery.confirmed_date, Delivery.id)
        )
    )


def write_off_leftover(db: Session, req: Requirement) -> Decimal:
    """선발주 남는 수량을 손실로 처리하기로 했으면, 들어온 고객 재고에서 그만큼 빼고
    손실 금액을 남긴다.
    아직 안 들어왔으면 입고될 때 마저 뺀다. 뺀 수량을 돌려준다."""
    if req.leftover_option != "loss":
        return ZERO
    todo = req.leftover_qty - req.written_off_qty
    line = db.get(PurchaseOrderLine, req.po_line_id) if req.po_line_id else None
    if todo <= 0 or line is None:
        return ZERO
    order = db.get(SalesOrder, req.order_id)
    assert order is not None
    taken = ZERO
    for lot in db.scalars(
        select(StockLot)
        .join(Delivery, StockLot.delivery_id == Delivery.id)
        .where(
            Delivery.line_id == line.id,
            StockLot.customer_id == order.customer_id,
            StockLot.qty > 0,
        )
        .order_by(StockLot.id.desc())
    ):
        take = min(lot.qty, todo - taken)
        if take <= 0:
            break
        lot.qty -= take
        taken += take
        req.loss_amount += (take * (lot.unit_cost or line.unit_price)).quantize(Decimal(1))
    if taken:
        req.written_off_qty += taken
        req.loss_on = clock.today()
        audit.record(
            db,
            "write_off",
            "mrp_requirement",
            req.id,
            summary=f"선발주 남는 {coded(line)} {taken:,.0f} 손실 처리",
        )
    return taken


# ================================================================ 편성 가능일 (14.4)


def received_qty(r: Requirement, line: PurchaseOrderLine) -> Decimal:
    """이 소요량에 들어온 수량: 재고 충당 + 그 발주 줄에 입고된 수량."""
    got = sum((d.received_qty or ZERO for d in line.deliveries if d.status == "received"), ZERO)
    return r.allocated_qty + got


def received_enough(r: Requirement, line: PurchaseOrderLine, job: Job | None = None) -> bool:
    """입고로 이 소요량이 끝났는가 (12/22: 창고에 들어왔는데 '미입고'로 남던 것).

    - 들어온 수량이 총소요 이상이면 끝 (발주 수량을 늘렸거나 남은 일정이 있어도).
    - 덜 들어왔는데 더 올 일정이 없으면(수량 부족·불합격으로 '부분 입고'로 끝남) 들어온 만큼으로
      진행한다. 모자란 수량은 작업계획에 경고로 보인다 (sheet_short).
      재납품 일정을 넣으면 다시 기다린다."""
    if received_qty(r, line) >= r.gross_qty:
        return True
    pending = [d for d in line.deliveries if d.status in rules.PENDING_DELIVERY]
    return not pending and line.status in ("partial", "done")


def sheet_short(db: Session, job: Job) -> list[tuple[Item, Decimal]]:
    """덜 들어온 채로 끝난 시트 자재: (자재, 모자란 수량). 작업계획 경고용 (12/22)."""
    out: list[tuple[Item, Decimal]] = []
    for r in db.scalars(
        select(Requirement).where(
            Requirement.job_id == job.id, Requirement.kind.in_(PLAN_GATE_KINDS)
        )
    ):
        line = db.get(PurchaseOrderLine, r.po_line_id) if r.po_line_id else None
        if line is None or r.net_qty <= 0 or not received_enough(r, line, job):
            continue
        short = r.gross_qty - received_qty(r, line)
        if short > 0:
            out.append((r.item, short))
    return out


def _covered_on(r: Requirement, line: PurchaseOrderLine | None, today: date) -> date | None:
    """Job 투입 시트를 채우는 날 (분할 납품이면 누적이 총소요에 닿는 날). 확약이 모자라면 None."""
    if r.net_qty <= 0:
        return today
    if line is None or line.status in ("draft", "ordered", "received", "adjust", "rejected"):
        return None
    have = r.allocated_qty
    for d in sorted(line.deliveries, key=lambda x: x.received_on or x.confirmed_date):
        if d.status not in ("received", "confirmed", "shipped"):
            continue  # 취소·반려, 공급사 확약 전 요청은 아직 아니다 (12/22)
        have += d.received_qty if d.status == "received" and d.received_qty else d.qty
        if have >= r.gross_qty:
            return d.received_on or d.confirmed_date
    return None


# 계획·편성을 막는 자재 = 원지·원단(시트)만 (12/16). 부자재(판재 등)·부속품은 확약·재고가 없어도
# 작업계획·확정·Job 준비 완료가 된다. 실적 때 재고가 모자라면 차감 못 한 만큼 경고만 남긴다.
PLAN_GATE_KINDS = ("sheet",)


def refresh_job_dates(db: Session, job: Job) -> None:
    """편성 가능일 = MAX(시트 자재가 채워지는 날) + 준비 여유. 부자재·부속품은 보지 않는다.

    예상 완료일 = 편성 가능일 + 인쇄 이후 리드타임.
    """
    today = clock.today()
    dates: list[date | None] = []
    for r in db.scalars(
        select(Requirement).where(
            Requirement.job_id == job.id, Requirement.kind.in_(PLAN_GATE_KINDS)
        )
    ):
        line = db.get(PurchaseOrderLine, r.po_line_id) if r.po_line_id else None
        if line is not None and r.net_qty > 0 and received_enough(r, line, job):
            got = [d.received_on for d in line.deliveries if d.status == "received"]
            dates.append(max((d for d in got if d), default=today))  # 들어온 날 (12/22)
            continue
        dates.append(_covered_on(r, line, today))
    if not dates or any(d is None for d in dates):
        job.ready_date = job.expected_done = None
    else:
        buffer = ceil_int(setting.get(db, setting.PREP_BUFFER_DAYS))
        ready = max(d for d in dates if d) + timedelta(days=buffer)
        job.ready_date = ready
        job.expected_done = ready + timedelta(days=setting.get(db, setting.AFTER_PRINT_LEAD_DAYS))
    prep_open = any(t.status in ("open", "working") for t in job.prep_tasks)
    if job.status in ("created", "preparing", "ready"):
        job.status = "ready" if job.ready_date and not prep_open else "preparing"


def sheet_status(db: Session, job: Job, today: date | None = None) -> tuple[str, date | None]:
    """인쇄 보드 신호등용 시트 자재 상태 (11.2).

    received(전량 입고·재고) / late(확약일 지남, 미입고) / confirmed(확약) / waiting(회신 대기)
    """
    today = today or clock.today()
    reqs = list(
        db.scalars(
            select(Requirement).where(
                Requirement.job_id == job.id, Requirement.kind.in_(PLAN_GATE_KINDS)
            )
        )
    )
    if not reqs:
        return "waiting", None
    state, last = "received", None
    for r in reqs:
        if r.net_qty <= 0:
            continue
        line = db.get(PurchaseOrderLine, r.po_line_id) if r.po_line_id else None
        if line is not None and line.status == "done":
            continue
        if line is not None and received_enough(r, line, job):
            continue  # 이 Job 몫은 들어왔다 (발주 줄은 덜 찼어도, 12/22)
        covered = _covered_on(r, line, today)
        if covered is None:
            return "waiting", None
        pending = [
            d for d in (line.deliveries if line else []) if d.status in ("confirmed", "shipped")
        ]
        if any(d.confirmed_date < today for d in pending):
            state = "late"
        elif state != "late":
            state = "confirmed"
        last = max(last, covered) if last else covered
    return state, last


def refresh_jobs_for(db: Session, lines: Iterable[PurchaseOrderLine]) -> list[Job]:
    job_ids = {
        r.job_id
        for ln in lines
        for r in db.scalars(select(Requirement).where(Requirement.po_line_id == ln.id))
        if r.job_id
    }
    jobs = [j for j in (db.get(Job, i) for i in job_ids) if j is not None]
    for j in jobs:
        refresh_job_dates(db, j)
    return jobs


# ================================================================ 포털 오늘 할 일 (17.7)


@dataclass
class PortalToday:
    to_reply: list[PurchaseOrderLine]
    to_ship: list[tuple[PurchaseOrderLine, Delivery]]
    pos: list[PurchaseOrder]


def portal_pos(db: Session, partner_id: int, *, open_only: bool = False) -> list[PurchaseOrder]:
    stmt = select(PurchaseOrder).where(
        PurchaseOrder.partner_id == partner_id, PurchaseOrder.status != "draft"
    )
    if open_only:
        stmt = stmt.where(PurchaseOrder.status == "sent")
    return list(db.scalars(stmt.order_by(PurchaseOrder.id.desc()).limit(100)).unique())


def portal_today(db: Session, partner_id: int, days: int = 7) -> PortalToday:
    pos = portal_pos(db, partner_id, open_only=True)
    horizon = clock.today() + timedelta(days=days)
    return PortalToday(
        to_reply=[ln for po in pos for ln in po.lines if ln.status in rules.WAITING_REPLY],
        to_ship=[
            (ln, d)
            for po in pos
            for ln in po.lines
            for d in ln.deliveries
            if d.status == "confirmed" and d.confirmed_date <= horizon
        ],
        pos=pos,
    )


@dataclass
class PurchaseTodo:
    drafts: list[PurchaseOrder]
    overdue: list[PurchaseOrder]
    needs_buyer: list[PurchaseOrderLine]


def todo(db: Session, limit: int = 50) -> PurchaseTodo:
    """구매 담당 '확인할 일': 발주 전 초안 · 회신 기한 초과 · 조정 요청/거절 (14.3·17.5)."""
    return PurchaseTodo(
        drafts=list(
            db.scalars(
                select(PurchaseOrder)
                .where(PurchaseOrder.status == "draft")
                .order_by(PurchaseOrder.id)
                .limit(limit)
            ).unique()
        ),
        overdue=overdue(db)[:limit],
        needs_buyer=list(
            db.scalars(
                select(PurchaseOrderLine)
                .where(PurchaseOrderLine.status.in_(rules.NEEDS_BUYER))
                .order_by(PurchaseOrderLine.id)
                .limit(limit)
            ).unique()
        ),
    )


def jobs_of_line(db: Session, line_id: int) -> list[Job]:
    """이 발주 라인을 기다리는 Job (소요량 → 발주 라인 연결)."""
    return list(
        db.scalars(
            select(Job)
            .join(Requirement, Requirement.job_id == Job.id)
            .where(Requirement.po_line_id == line_id)
            .order_by(Job.code)
        ).unique()
    )


@dataclass
class SheetStockRow:
    """원지·원단 재고 한 줄 = 품목 + 규격 (장×폭, 12/20)."""

    item: Item
    size: SheetSize
    on_hand: Decimal = ZERO  # 사내 재고 (고객 전용 포함)
    customer: Decimal = ZERO  # 그 중 고객 전용 (선발주)
    at_partner: Decimal = ZERO  # 외주처 보관 (직납)
    incoming: Decimal = ZERO  # 입고 예정 (확약·출하 통지)
    requested: Decimal = ZERO  # 공급사 확약 대기 (추가·재납품 요청)
    next_date: date | None = None  # 가장 이른 입고 예정일
    lots: list[StockLot] | None = None


def sheet_stock(db: Session, q: str | None = None) -> list[SheetStockRow]:
    """원지·원단 재고 (12/23 생산관리): 품목·규격별 사내·고객 전용·외주처 보관 재고와 입고 예정."""
    rows: dict[tuple[int, SheetSize], SheetStockRow] = {}

    def row(item: Item, size: SheetSize) -> SheetStockRow:
        r = rows.get((item.id, size))
        if r is None:
            r = rows[item.id, size] = SheetStockRow(item, size, lots=[])
        return r

    like = f"%{q.strip()}%" if q and q.strip() else None
    stmt = (
        select(StockLot)
        .join(Item, StockLot.item_id == Item.id)
        .where(StockLot.qty > 0, Item.category.in_(SHEET_CATEGORIES))
    )
    if like:
        stmt = stmt.where(Item.name.ilike(like) | Item.code.ilike(like))
    for lot in db.scalars(stmt.order_by(StockLot.received_on.nulls_last(), StockLot.id)):
        r = row(lot.item, lot.size)
        assert r.lots is not None
        r.lots.append(lot)
        if lot.holder_partner_id is not None:
            r.at_partner += lot.qty
        else:
            r.on_hand += lot.qty
            if lot.customer_id is not None:
                r.customer += lot.qty
    stmt2 = (
        select(Delivery, PurchaseOrderLine)
        .join(PurchaseOrderLine, Delivery.line_id == PurchaseOrderLine.id)
        .join(Item, PurchaseOrderLine.item_id == Item.id)
        .where(
            Item.category.in_(SHEET_CATEGORIES),
            Delivery.status.in_(rules.PENDING_DELIVERY),
            PurchaseOrderLine.status.notin_(("draft", "cancelled", "rejected")),
        )
    )
    if like:
        stmt2 = stmt2.where(Item.name.ilike(like) | Item.code.ilike(like))
    for d, ln in db.execute(stmt2).all():
        r = row(ln.item, ln.size)
        if d.status == "requested":
            r.requested += d.qty
            continue
        r.incoming += d.ship_qty or d.qty
        if r.next_date is None or d.confirmed_date < r.next_date:
            r.next_date = d.confirmed_date
    return sorted(rows.values(), key=lambda r: (r.item.code, r.size.length or 0, r.size.width or 0))


def recent_lots(db: Session, limit: int = 30) -> list[StockLot]:
    return list(db.scalars(select(StockLot).order_by(StockLot.id.desc()).limit(limit)))


def requirements(db: Session, *, job_id: int | None = None, order_id: int | None = None):
    stmt = select(Requirement)
    if job_id is not None:
        stmt = stmt.where(Requirement.job_id == job_id)
    if order_id is not None:
        stmt = stmt.where(Requirement.order_id == order_id)
    return list(db.scalars(stmt.order_by(Requirement.kind, Requirement.id)))
