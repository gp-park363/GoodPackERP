"""원지·원단 선발주와 맞춰 보기, 남는 수량 처리 (v1.4 3.10, 2장 결정 34).

가발주(등록 상태 발주서)·1차 확정 발주서에서 생산 확정
전에 권한자가 원지·원단을 먼저 발주한다.
판 구성이 확정되기 전에도 된다.
    규격·자재 = 확정값(판 구성 시트 자재) → 없으면 요청값
                (의뢰 제품의 희망 원지·원단, 품목 기준 원지)
    수량 = 발주서 라인이 고른 견적 수량 구간의 산출 시트 수 → 없으면 직접 입력
발주 줄에는 "선발주 · 판 구성 미확정"을 적고, 소요량은 발주서에 연결한다 (Job은 비워 둔다).
들어온 원지는 그 고객 전용 재고가 된다.

생산 확정 때 Job 투입 시트와 맞춰 본다 (production.create_jobs → reconcile):
    규격·자재 같음, 수량 같거나 많음 → Job에 연결. 남는 수량은 옵션대로
    수량 부족 → 모자란 만큼 MRP가 재고 충당 → 추가 발주 초안
    규격·자재 다름 → 발주 초안이면 지우고 MRP가 맞는 자재로 새로.
                     이미 보냈으면 경고 + 남는 수량 옵션
남는 수량 옵션 (설정 기본값 + 건별): 고객 재고로 둔다 / 그달 손실로 뺀다.

단가 (12/16): 공급사 단가가 없어도 견적에서 산출한 시트 단가로 발주한다. 기준 단가 후보
(견적 산출 → 표준 단가)를 보여 주고 영업이 공급사·단가를 최종 확정한다.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit, clock, setting
from app.core.errors import BusinessError
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item, Partner
from app.domain.masterdata.sheet_size import SHEET_CATEGORIES, SheetSize
from app.domain.material import service as mat
from app.domain.material.models import PurchaseOrder, PurchaseOrderLine, Requirement
from app.domain.production.models import Job
from app.domain.sales.models import Quote, QuoteTier, SalesOrder

ZERO = Decimal(0)
NOTE = "선발주 · 판 구성 미확정"
LEFTOVER = {"stock": "고객 재고", "loss": "손실 처리"}


@dataclass
class Suggestion:
    item: Item
    size: SheetSize  # 비어 있으면 선발주할 때 직접 넣는다
    qty: int | None  # 견적 산출 시트 수 (없으면 직접 입력)
    source: str  # "판 구성 확정값" / "작성 중 판 값" / "품목 기준 원지"
    lines: list[str]  # 근거 발주서 라인 품목 코드


def suggest(db: Session, order: SalesOrder) -> list[Suggestion]:
    """선발주 기본값: 시트 자재·규격별 수량. 같은 판 구성 라인은 시트를 같이 써서 한 번만 센다."""
    groups: dict[
        tuple[str, int], tuple[list[tuple[int, SheetSize]], int | None, str, list[str]]
    ] = {}
    for ln in order.lines:
        if ln.status == "cancelled" or ln.demand_kind != "order" or ln.released_at:
            continue
        lay = ln.layout
        if lay is not None and lay.status == "confirmed" and lay.sheet_item_id:
            sheets = lay.sheets
            source = "판 구성 확정값"
        elif lay is not None and lay.sheet_item_id:
            sheets = lay.sheets  # 판 먼저 구조: 확정 전 판(견적 판)의 원지·규격 (12/24)
            source = "작성 중 판 값"
        else:
            pairs = (
                (ln.item.base_sheet_item_id, ln.item.size),
                (ln.item.base_liner_item_id, ln.item.liner_size),
            )
            sheets = [(i, sz) for i, sz in pairs if i]
            source = "품목 기준 원지"
        if not sheets:
            continue
        tier = db.get(QuoteTier, ln.quote_tier_id) if ln.quote_tier_id else None
        need = tier.sheets if tier and tier.sheets else None
        if need is None and lay is not None:  # 견적 안 (12/31): 수량 ÷ 판의 조 (올림)
            up = next((x.up for x in lay.lines if x.item_id == ln.item_id), 0)
            need = -(-int(ln.qty) // up) if up else None
        key = ("layout", ln.layout_id) if ln.layout_id else ("line", ln.id)
        if key in groups:
            old, old_qty, old_src, codes = groups[key]
            qty = max(q for q in (old_qty, need) if q is not None) if old_qty or need else None
            groups[key] = (old, qty, old_src, [*codes, ln.item.code])
        else:
            groups[key] = (sheets, need, source, [ln.item.code])
    by_item: dict[tuple[int, SheetSize], Suggestion] = {}
    for sheets, qty, source, codes in groups.values():
        for item_id, size in sheets:
            s = by_item.get((item_id, size))
            if s is None:
                item = db.get(Item, item_id)
                assert item is not None
                by_item[item_id, size] = Suggestion(item, size, qty, source, list(codes))
            else:
                s.qty = (s.qty or 0) + (qty or 0) or None
                s.lines += codes
    return sorted(by_item.values(), key=lambda s: (s.item.code, s.size.text))


@dataclass
class PriceBasis:
    """선발주 기준 단가 후보 (기준 단위당, 원지는 매당)."""

    source: str  # 견적 산출 / 품목 단가 / 표준 단가 / 자재 단가
    partner: Partner | None  # 모르면 None (영업이 고른다)
    price: Decimal
    detail: str


def price_bases(db: Session, order: SalesOrder, item: Item, size: SheetSize) -> list[PriceBasis]:
    """기준 단가 후보: ① 견적에서 같은 규격으로 산출한 시트·합지 원단 단가 ② 공급사별 표준 단가."""
    options = md.sheet_price_options(db, item, size)
    out: list[PriceBasis] = []
    q = db.get(Quote, order.quote_id) if order.quote_id else None
    if q is not None:  # 확정 견적 안 (12/31): 고른 안의 시트·합지 원단 단가
        for opt in (o for o in q.options if o.chosen):
            for which, size_of in (("sheet", opt.size), ("liner", opt.liner_size)):
                price = getattr(opt, f"{which}_price")
                if getattr(opt, f"{which}_item_id") != item.id or not price or size_of != size:
                    continue
                same = next(
                    (o for o in options if abs(o.per_sheet - price) < Decimal("0.01")), None
                )
                out.append(
                    PriceBasis(
                        "견적 산출",
                        same.partner if same else None,
                        price,
                        f"견적 {q.code} {opt.name}",
                    )
                )
                break
            if out:
                break
    if q is not None and not out:
        for ln in q.lines:
            for which in ("sheet", "liner"):
                price = getattr(ln, f"{which}_price")
                if getattr(ln, f"{which}_item_id") != item.id or not price:
                    continue
                if ln.size_of(which) != size:  # 다른 규격으로 산출한 매당 단가는 기준이 아니다
                    continue
                # 견적에서 고른 공급사: 단가가 같은 후보 (견적 줄에는 공급사를 두지 않는다)
                same = next(
                    (o for o in options if abs(o.per_sheet - price) < Decimal("0.01")), None
                )
                out.append(
                    PriceBasis(
                        "견적 산출",
                        same.partner if same else None,
                        price,
                        f"견적 {q.code} {ln.item.name}",
                    )
                )
                break
            if out:
                break
    for o in options:
        out.append(PriceBasis(o.source, o.partner, o.per_sheet, o.label))
    return out


def preorders(db: Session, order_id: int) -> list[Requirement]:
    return list(
        db.scalars(
            select(Requirement)
            .where(Requirement.order_id == order_id, Requirement.preorder)
            .order_by(Requirement.id)
        )
    )


def po_line_of(db: Session, req: Requirement) -> PurchaseOrderLine | None:
    return db.get(PurchaseOrderLine, req.po_line_id) if req.po_line_id else None


def open_for_preorder(order: SalesOrder) -> bool:
    """등록 상태, 또는 1차 확정 뒤 생산 확정 전 라인이 남은 발주서 (변경 검토 3.1·7.3)."""
    if order.status == "draft":
        return True
    return order.status == "confirmed" and any(
        ln.status == "confirmed" and ln.released_at is None and ln.demand_kind == "order"
        for ln in order.lines
    )


def create(
    db: Session,
    order: SalesOrder,
    item_id: int,
    qty: Decimal,
    need: date | None = None,
    note: str | None = None,
    *,
    partner_id: int | None = None,
    unit_price: Decimal | None = None,
    size: SheetSize | None = None,
) -> Requirement:
    """가발주·1차 확정 발주서에서 원지·원단 선발주 → 발주서 초안 (구매 담당이 확인 후 발주).
    공급사·단가는 영업이 확정한 값, 비우면 첫 기준 단가 (견적 산출 → 표준 단가, 12/16).
    규격을 비우면 제안 규격 (이 자재의 제안이 한 규격일 때만, 12/20)."""
    if not open_for_preorder(order):
        raise BusinessError("선발주는 생산 확정 전 발주서에서만 해요.")
    item = db.get(Item, item_id)
    if item is None or item.category not in SHEET_CATEGORIES:
        raise BusinessError("원지·원단 품목만 선발주할 수 있어요.")
    if qty <= 0:
        raise BusinessError("수량은 0보다 커야 해요.")
    if not size:
        sizes = {s.size for s in suggest(db, order) if s.item.id == item.id and s.size}
        size = next(iter(sizes)) if len(sizes) == 1 else None
    size = mat.require_size(item, size)
    bases = price_bases(db, order, item, size)
    first = bases[0] if bases else None
    if partner_id is None:  # 공급사를 아는 첫 기준 단가 (견적 산출은 공급사가 없을 수 있다)
        partner_id = next((b.partner.id for b in bases if b.partner is not None), None)
    if unit_price is None and first is not None:
        unit_price = first.price
    if partner_id is None or db.get(Partner, partner_id) is None:
        raise BusinessError(f"{item.code} 공급사를 골라 주세요.", "발주할 공급사를 정해야 해요.")
    if unit_price is None or unit_price <= 0:
        raise BusinessError(f"{item.code} 단가를 넣어 주세요.", "견적 산출·표준 단가가 없어요.")
    basis = next(
        (
            b.source
            for b in bases
            if b.price == unit_price and b.partner and b.partner.id == partner_id
        ),
        None,
    ) or next((b.source for b in bases if b.price == unit_price), None)
    price_note = f"단가 {basis}" if basis else "단가 영업 확정"
    req = Requirement(
        order_id=order.id,
        item_id=item.id,
        sheet_length=size.length,
        sheet_width=size.width,
        kind="sheet",
        gross_qty=qty,
        allocated_qty=ZERO,
        net_qty=qty,
        unit_code=item.base_unit,
        need_date=need or mat.need_date(db, order.due_date),
        action="purchase",
        note=f"{NOTE}{f' · {note}' if note else ''}",
        preorder=True,
    )
    db.add(req)
    db.flush()
    (po,) = mat.draft_purchase_orders(db, [req], {req.id: (partner_id, unit_price)})
    line = po_line_of(db, req)
    assert line is not None
    line.preorder_order_id, line.note = order.id, f"{NOTE} · {price_note}"
    audit.record(
        db,
        "preorder",
        "sales_order",
        order.id,
        summary=f"{order.code} {item.code} {size.text} {qty:,.0f}{item.base_unit} 선발주 "
        f"→ {po.code} ({price_note} {unit_price:,.2f}원)",
    )
    return req


def _drop_draft_line(db: Session, req: Requirement) -> bool:
    """발주 초안이면 발주 줄을 지운다 (발주서가 비면 발주서도). 이미 보냈으면 False."""
    line = po_line_of(db, req)
    if line is None:
        return True
    po = db.get(PurchaseOrder, line.po_id)
    if po is None or po.status != "draft":
        return False
    req.po_line_id = None
    db.flush()
    po.lines.remove(line)
    db.flush()
    if not po.lines:
        db.delete(po)
    return True


def cancel(db: Session, req: Requirement) -> None:
    """선발주 취소: 발주서를 보내기 전에만."""
    if not req.preorder or req.matched_at is not None:
        raise BusinessError("맞춰 보기 전 선발주만 취소할 수 있어요.")
    if not _drop_draft_line(db, req):
        raise BusinessError("이미 보낸 발주예요. 구매 담당이 공급사와 취소를 정해 주세요.")
    audit.record(db, "preorder_cancel", "sales_order", req.order_id, summary=req.item.code)
    db.delete(req)
    db.flush()


def _unmatched(db: Session, order_id: int) -> list[Requirement]:
    return [r for r in preorders(db, order_id) if r.matched_at is None]


def cancel_impact(db: Session, order: SalesOrder) -> list[str]:
    """발주서 취소 영향 (12/23): 쓸 Job이 없게 되는 선발주."""
    if order.status == "cancelled":
        return []
    default = LEFTOVER[setting.get(db, setting.PREORDER_LEFTOVER)]
    out = []
    for r in _unmatched(db, order.id):
        line = po_line_of(db, r)
        po = db.get(PurchaseOrder, line.po_id) if line else None
        if po is None or po.status == "draft":
            out.append(f"선발주 {mat.coded(r)}: 발주 초안을 지워요")
        else:
            out.append(
                f"선발주 {mat.coded(r)} {r.gross_qty:,.0f}{r.unit_code}: 이미 보낸 발주라 "
                f"남는 수량({default})으로 둬요. 발주서 선발주 탭에서 바꿔요"
            )
    return out


def settle_cancelled(db: Session, req: Requirement) -> str:
    """발주서 취소 정리 (12/23): 쓸 Job이 없는 선발주. 발주 초안이면 지우고, 보낸 발주면
    전부 남는 수량으로 두고 기본 처리(고객 재고·손실)를 한다. 처리는 선발주 탭에서 바꾼다."""
    order = db.get(SalesOrder, req.order_id)
    if order is None or order.status != "cancelled":
        raise BusinessError("취소된 발주서의 선발주만 정리해요.")
    if not req.preorder or req.matched_at is not None:
        raise BusinessError("이미 정리한 선발주예요.")
    code = mat.coded(req)
    if _drop_draft_line(db, req):
        audit.record(
            db,
            "preorder_cancel",
            "sales_order",
            order.id,
            summary=f"{code} 발주서 취소로 초안 삭제",
        )
        db.delete(req)
        db.flush()
        return f"선발주 {code}: 발주 초안을 지웠어요"
    default = setting.get(db, setting.PREORDER_LEFTOVER)
    left = req.gross_qty
    req.matched_at = clock.now()
    req.gross_qty = req.net_qty = ZERO
    req.leftover_qty, req.leftover_option = left, default
    mat.write_off_leftover(db, req)
    audit.record(
        db,
        "preorder_match",
        "sales_order",
        order.id,
        summary=f"{code} 발주서 취소: 남는 {left:,.0f} → {LEFTOVER[default]}",
    )
    db.flush()
    return f"선발주 {code}: {left:,.0f}{req.unit_code} 남는 수량 → {LEFTOVER[default]}"


def on_order_cancelled(db: Session, order: SalesOrder, reason: str | None) -> list[str]:
    """발주서 취소 훅: 쓸 Job이 없는 선발주를 정리한다."""
    return [settle_cancelled(db, r) for r in _unmatched(db, order.id)]


def reconcile(
    db: Session, order: SalesOrder, jobs: Sequence[Job], *, final: bool = True
) -> tuple[dict[tuple[int, int], Decimal], list[str]]:
    """생산 확정: 선발주를 Job 투입 시트와 맞춰 본다. (Job, 품목)별 채운 수량과 안내를 돌려준다.
    final이 아니면(발주서에 생산 확정 전 라인이 남음) 이번
    Job에 안 쓴 선발주는 다음 확정까지 둔다."""
    default = setting.get(db, setting.PREORDER_LEFTOVER)
    needs = [
        (job, sheet_id, size, Decimal(job.input_sheets))
        for job in jobs
        for sheet_id, size in job.layout.sheets
    ]
    covered: dict[tuple[int, int], Decimal] = {}
    msgs: list[str] = []
    for pre in preorders(db, order.id):
        if pre.matched_at is not None:
            continue
        left = pre.gross_qty
        for job, item_id, size, need in needs:
            if item_id != pre.item_id or size != pre.size or left <= 0:
                continue
            key = (job.id, item_id)
            take = min(left, need - covered.get(key, ZERO))
            if take <= 0:
                continue
            covered[key] = covered.get(key, ZERO) + take
            left -= take
            if pre.job_id is None:
                pre.job_id = job.id
                line = po_line_of(db, pre)
                if line is not None:
                    line.job_id = job.id
        used = pre.gross_qty - left
        code = mat.coded(pre)
        if used == 0 and not final:
            continue
        if used == 0 and _drop_draft_line(db, pre):
            msgs.append(f"선발주 {code}: 판 구성 시트 자재·규격과 달라 발주 초안을 지웠어요.")
            audit.record(
                db, "preorder_drop", "sales_order", order.id, summary=f"{code} 자재·규격 다름"
            )
            db.delete(pre)
            continue
        pre.matched_at = clock.now()
        if used == 0:
            msgs.append(
                f"선발주 {code}: 판 구성 시트 자재·규격과 달라요. 이미 보낸 발주라 "
                f"{pre.gross_qty:,.0f}매를 남는 수량({LEFTOVER[default]})으로 둬요."
            )
        elif left > 0:
            msgs.append(
                f"선발주 {code}: {used:,.0f}매 Job에 연결, 남는 {left:,.0f}매 → {LEFTOVER[default]}"
            )
        else:
            msgs.append(f"선발주 {code}: {used:,.0f}매 Job에 연결")
        # 소요량은 Job이 쓰는 만큼으로 줄이고, 남는 수량은 따로 (발주 수량은 그대로)
        pre.gross_qty = pre.net_qty = used
        if left > 0:
            pre.leftover_qty, pre.leftover_option = left, default
            mat.write_off_leftover(db, pre)
    for (job_id, item_id), qty in covered.items():
        need = next(n for j, i, _, n in needs if j.id == job_id and i == item_id)
        if qty < need:
            item = db.get(Item, item_id)
            assert item is not None
            msgs.append(
                f"선발주 {item.code}: {need - qty:,.0f}매 모자라 추가 발주 초안을 만들어요."
            )
    if msgs:
        audit.record(db, "preorder_match", "sales_order", order.id, summary="; ".join(msgs))
    db.flush()
    return covered, msgs


def decide_leftover(db: Session, req: Requirement, option: str) -> None:
    """남는 수량 처리를 건별로 바꾼다. 손실로 이미 뺀 수량은 되돌리지 않는다."""
    if option not in LEFTOVER:
        raise BusinessError("남는 수량은 고객 재고 또는 손실 처리예요.")
    if not req.preorder or req.leftover_qty <= 0:
        raise BusinessError("남는 수량이 없는 선발주예요.")
    if req.written_off_qty > 0 and option == "stock":
        raise BusinessError("이미 손실로 처리한 수량이 있어요.")
    req.leftover_option = option
    mat.write_off_leftover(db, req)
    audit.record(
        db,
        "leftover",
        "mrp_requirement",
        req.id,
        summary=f"{req.item.code} 남는 {req.leftover_qty:,.0f} → {LEFTOVER[option]}",
    )


def losses(db: Session, month: str | None = None) -> list[Requirement]:
    """선발주 남는 수량 손실 (원가·손익에서 손실로 본다). month가 없으면 전체 기간."""
    stmt = select(Requirement).where(Requirement.loss_on.is_not(None), Requirement.loss_amount > 0)
    if month:
        start = date.fromisoformat(f"{month}-01")
        end = date(start.year + (start.month == 12), start.month % 12 + 1, 1)
        stmt = stmt.where(Requirement.loss_on >= start, Requirement.loss_on < end)
    return list(db.scalars(stmt.order_by(Requirement.loss_on, Requirement.id)))
