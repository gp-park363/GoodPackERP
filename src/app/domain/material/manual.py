"""부자재·부속품 직접 발주 (12/16, 자재구매).

MRP(고객 발주 확정)가 만드는 발주와 달리 구매 담당이 공급사·품목·수량을 골라 발주서를 만든다.
재고 보충용이라 Job에 묶지 않는다. 입고하면 일반 재고가 되고 MRP가 재고 충당에 쓴다.
발주서를 만든 뒤(작성)는 MRP 발주와 같다: 고치기 → 발주하기 → 공급사 회신 → 입고.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit, numbering
from app.core.errors import BusinessError
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata.models import Item, MaterialPrice, Partner
from app.domain.material import service as mat
from app.domain.material.models import Delivery, PurchaseOrder, PurchaseOrderLine, Requirement

CATEGORIES = ("R", "A")  # 부자재 · 부속품
ZERO = Decimal(0)


@dataclass
class LineInput:
    item_id: int
    qty: Decimal
    unit_price: Decimal | None = None  # 비우면 그 공급사 단가 → 기준 단가 → 0
    required_date: date | None = None
    note: str | None = None


def cats_of(group: str | None) -> tuple[str, ...]:
    """구분의 분류: acc = 구매 부속품(A, 영업), sub = 부자재(R, 관리), 없으면 둘 다."""
    return GROUPS[group][1] if group in ("acc", "sub") else CATEGORIES


def items(db: Session, group: str | None = None) -> list[Item]:
    """직접 발주할 수 있는 품목: 사용 중인 부자재·부속품 (구분을 주면 그 구분만)."""
    return list(
        db.scalars(
            select(Item)
            .where(Item.category.in_(cats_of(group)), Item.is_active.is_(True))
            .order_by(Item.category.desc(), Item.name, Item.code)
        )
    )


def suppliers(db: Session) -> list[Partner]:
    return list(
        db.scalars(
            select(Partner)
            .where(Partner.kind.in_(md_rules.SUPPLIER_KINDS), Partner.is_active.is_(True))
            .order_by(Partner.name)
        )
    )


def default_price(db: Session, item: Item, partner_id: int) -> Decimal:
    """그 공급사 단가, 없으면 기본 공급사 단가, 그것도 없으면 0 (발주서에서 고친다)."""
    sp = mat.supplier_price(db, item, partner_id) or mat.supplier_price(db, item)
    return sp[1] if sp else ZERO


def price_table(
    db: Session, items: list[Item]
) -> tuple[dict[int, dict[int, Decimal]], dict[int, Decimal]]:
    """화면에 먼저 보여 줄 단가: ({공급사: {품목: 그 공급사 단가}}, {품목: 기준 단가}).
    기준 단가 = 기본 공급사 단가 (그 공급사 단가가 없을 때). 모두 기준 단위당."""
    ids = {it.id: it for it in items}
    by_partner: dict[int, dict[int, Decimal]] = {}
    pairs = db.execute(
        select(MaterialPrice.item_id, MaterialPrice.partner_id)
        .where(MaterialPrice.item_id.in_(ids), MaterialPrice.is_active.is_(True))
        .distinct()
    ).all()
    for item_id, partner_id in pairs:
        sp = mat.supplier_price(db, ids[item_id], partner_id)
        if sp:
            by_partner.setdefault(partner_id, {})[item_id] = sp[1]
    base = {it.id: sp[1] for it in items if (sp := mat.supplier_price(db, it))}
    return by_partner, base


def _item(db: Session, item_id: int) -> Item:
    item = db.get(Item, item_id)
    if item is None or item.category not in CATEGORIES or not item.is_active:
        raise BusinessError("부자재·부속품만 직접 발주할 수 있어요.")
    return item


def _line(db: Session, po: PurchaseOrder, seq: int, row: LineInput) -> PurchaseOrderLine:
    item = _item(db, row.item_id)
    if row.qty <= 0:
        raise BusinessError(f"{item.name}: 수량은 0보다 커야 해요.")
    if row.unit_price is not None and row.unit_price < 0:
        raise BusinessError(f"{item.name}: 단가를 확인해 주세요.")
    price = row.unit_price if row.unit_price is not None else default_price(db, item, po.partner_id)
    return PurchaseOrderLine(
        seq=seq,
        item_id=item.id,
        qty=row.qty,
        unit_code=item.base_unit,
        unit_price=price,
        required_date=row.required_date,
        status="draft",
        note=row.note,
    )


def create(
    db: Session,
    partner_id: int | None,
    rows: list[LineInput],
    note: str | None = None,
    *,
    group: str | None = None,
) -> PurchaseOrder:
    """발주서 (작성 상태). 같은 품목을 여러 줄 넣어도 된다 (요청 입고일이 다르면).
    group(acc 구매 부속품 / sub 부자재)을 주면 그 구분 품목만 (발주 담당이 다르다, 12/24)."""
    partner = db.get(Partner, partner_id) if partner_id else None
    if partner is None or partner.kind not in md_rules.SUPPLIER_KINDS or not partner.is_active:
        raise BusinessError("공급사를 골라 주세요.")
    if not rows:
        raise BusinessError("발주할 품목을 한 줄 이상 넣어 주세요.")
    if group:
        check_group(db, [r.item_id for r in rows], group)
    po = PurchaseOrder(
        code=numbering.next_number(db, "purchase_order"),
        partner_id=partner.id,
        status="draft",
        ship_to=mat.ship_to_text(None),
        note=note or f"{GROUPS[group][0] if group else '부자재·부속품'} 발주",
    )
    db.add(po)
    db.flush()
    for i, row in enumerate(rows, start=1):
        po.lines.append(_line(db, po, i * 10, row))
    db.flush()
    audit.record(
        db, "create", "purchase_order", po.id, summary=f"{po.code} 직접 발주 {len(rows)}품목"
    )
    return po


def check_group(db: Session, item_ids: list[int], group: str) -> None:
    cats = cats_of(group)
    for item_id in item_ids:
        it = db.get(Item, item_id)
        if it is not None and it.category not in cats:
            raise BusinessError(
                f"{it.name}은(는) {GROUPS[group][0]} 품목이 아니에요.",
                "구매 부속품은 영업, 부자재는 관리가 따로 발주해요.",
            )


def add_line(db: Session, po: PurchaseOrder, row: LineInput) -> PurchaseOrderLine:
    """작성 중인 발주서에 부자재·부속품 줄 추가 (MRP 발주서에도)."""
    if po.status != "draft":
        raise BusinessError("발주하기 전에만 품목을 더할 수 있어요.")
    seq = max((ln.seq for ln in po.lines), default=0) + 10
    line = _line(db, po, seq, row)
    po.lines.append(line)
    db.flush()
    audit.record(db, "add_line", "purchase_order", po.id, summary=f"{po.code} + {line.item.code}")
    return line


def remove_line(db: Session, po: PurchaseOrder, line: PurchaseOrderLine) -> None:
    """작성 중인 발주서에서 직접 넣은 줄 빼기. MRP·선발주·구매 완제품 줄은 소요와 묶여 있어
    빼지 않는다 (수량을 고치거나 발주서를 취소한다)."""
    if po.status != "draft":
        raise BusinessError("발주하기 전에만 품목을 뺄 수 있어요.")
    linked = db.scalar(select(Requirement.id).where(Requirement.po_line_id == line.id).limit(1))
    if linked or line.job_id or line.preorder_order_id or line.order_line_id:
        raise BusinessError("고객 발주·Job 소요로 만든 줄은 뺄 수 없어요.", "수량을 고쳐 주세요.")
    if len(po.lines) == 1:
        raise BusinessError("마지막 품목이에요.", "발주서를 취소해 주세요.")
    code = line.item.code
    po.lines.remove(line)
    db.flush()
    audit.record(db, "remove_line", "purchase_order", po.id, summary=f"{po.code} − {code}")


def is_manual(db: Session, line: PurchaseOrderLine) -> bool:
    """직접 넣은 줄 (뺄 수 있다)."""
    if line.job_id or line.preorder_order_id or line.order_line_id:
        return False
    return db.scalar(select(Requirement.id).where(Requirement.po_line_id == line.id)) is None


# ================================================================ 자재구매 구분 (12/16)
#
# 자재구매 화면을 원지·원단 / 부자재·부속품으로 나눠 본다. 발주서는 품목이 섞일 수 있어
# (같은 공급사 MRP 초안) 해당 구분 품목이 한 줄이라도 있으면 그 구분에 보인다.

# 12/24: 구매 부속품(A)은 영업이 발주·정산하고 생산관리가 입고, 부자재(R)는 관리
GROUPS: dict[str, tuple[str, tuple[str, ...]]] = {
    "sheet": ("원지·원단", ("P", "S")),
    "acc": ("구매 부속품", ("A",)),
    "sub": ("부자재", ("R",)),
}
OPEN_LINE = ("ordered", "received", "confirmed", "adjust", "shipped", "partial")
SUB_REQ_KINDS = ("plate", "accessory")


def group_of(item: Item) -> str | None:
    """품목의 구분: sheet(원지·원단) / acc(구매 부속품) / sub(부자재) / None(구매 완제품 등)."""
    return next((g for g, (_, cats) in GROUPS.items() if item.category in cats), None)


def groups_of(po: PurchaseOrder) -> set[str | None]:
    return {group_of(ln.item) for ln in po.lines}


def in_group(po: PurchaseOrder, group: str | None) -> bool:
    if not group:
        return True
    cats = GROUPS[group][1]
    return any(ln.item.category in cats for ln in po.lines)


def line_in_group(line: PurchaseOrderLine, group: str | None) -> bool:
    return not group or line.item.category in GROUPS[group][1]


def open_qty(line: PurchaseOrderLine) -> Decimal:
    """발주 잔량: 발주했고 아직 안 들어온 수량."""
    if line.status not in OPEN_LINE:
        return ZERO
    got = sum((d.received_qty or ZERO for d in line.deliveries if d.status == "received"), ZERO)
    return max(line.qty - got, ZERO)


@dataclass
class StockRow:
    item: Item
    on_hand: Decimal
    available: Decimal
    on_order: Decimal  # 발주 잔량 (전체)
    unordered: Decimal  # 진행 중 Job의 미발주 소요 (공급사 단가 없어 MRP가 발주 못 한 것 등)
    free_order: Decimal  # 소요에 묶이지 않은 발주 잔량 (직접 발주)

    @property
    def short(self) -> Decimal:
        """부족 = 미발주 소요 − 가용 재고 − 직접 발주 잔량."""
        return max(self.unordered - self.available - self.free_order, ZERO)


def stock_rows(db: Session, group: str | None = None) -> list[StockRow]:
    """부자재·부속품 재고·발주·소요 현황 (구분을 주면 그 구분만). 부족한 품목 먼저."""
    from app.domain.production.models import JOB_ENDED, Job

    items_ = items(db, group)
    ids = [it.id for it in items_]
    linked = set(
        db.scalars(select(Requirement.po_line_id).where(Requirement.po_line_id.is_not(None)))
    )
    on_order: dict[int, Decimal] = {}
    free: dict[int, Decimal] = {}
    for ln in db.scalars(
        select(PurchaseOrderLine).where(
            PurchaseOrderLine.item_id.in_(ids), PurchaseOrderLine.status.in_(OPEN_LINE)
        )
    ):
        q = open_qty(ln)
        on_order[ln.item_id] = on_order.get(ln.item_id, ZERO) + q
        if ln.id not in linked:
            free[ln.item_id] = free.get(ln.item_id, ZERO) + q
    need: dict[int, Decimal] = {}
    for r in db.scalars(
        select(Requirement)
        .join(Job, Job.id == Requirement.job_id)
        .where(
            Requirement.item_id.in_(ids),
            Requirement.kind.in_(SUB_REQ_KINDS),
            Requirement.po_line_id.is_(None),
            Requirement.net_qty > 0,
            Job.status.notin_(JOB_ENDED),
        )
    ):
        need[r.item_id] = need.get(r.item_id, ZERO) + r.net_qty
    rows = [
        StockRow(
            it,
            mat.on_hand(db, it.id),
            mat.available(db, it.id),
            on_order.get(it.id, ZERO),
            need.get(it.id, ZERO),
            free.get(it.id, ZERO),
        )
        for it in items_
    ]
    rows.sort(key=lambda r: (r.short <= 0, r.item.category != "R", r.item.name))
    return rows


# ================================================================ 일정 없이 입고 (12/16)
#
# 부자재·부속품은 공급사 회신·납품 일정(확약)이 없어도 발주한 물건이 들어오면 바로 입고한다.
# 받은 날로 납품 일정 한 줄을 만들고 그 줄을 입고 처리한다 (입고 이력·Lot은 일반 입고와 같다).


def unscheduled_lines(db: Session) -> list[tuple[PurchaseOrder, PurchaseOrderLine, Decimal]]:
    """일정 없이 입고할 수 있는 줄: 발주한 부자재·부속품 중 덜 들어온 것 (본사 입고만)."""
    out = []
    for ln in db.scalars(
        select(PurchaseOrderLine)
        .join(PurchaseOrder, PurchaseOrder.id == PurchaseOrderLine.po_id)
        .join(Item, Item.id == PurchaseOrderLine.item_id)
        .where(
            PurchaseOrder.status == "sent",
            PurchaseOrder.deliver_partner_id.is_(None),
            Item.category.in_(CATEGORIES),
            PurchaseOrderLine.status.in_(OPEN_LINE),
        )
        .order_by(PurchaseOrder.id, PurchaseOrderLine.seq)
    ).unique():
        left = open_qty(ln)
        if left > 0:
            po = db.get(PurchaseOrder, ln.po_id)
            assert po is not None
            out.append((po, ln, left))
    return out


def receive_unscheduled(
    db: Session,
    po: PurchaseOrder,
    line: PurchaseOrderLine,
    qty: Decimal,
    location_id: int | None,
    received_on: date | None = None,
):
    """회신·확약 없이 들어온 부자재·부속품 입고. 다 들어오면 남은 납품 일정은 취소한다."""
    from app.core import clock

    if line.po_id != po.id or line.item.category not in CATEGORIES:
        raise BusinessError("부자재·부속품만 일정 없이 입고할 수 있어요.")
    if po.status != "sent" or line.status not in OPEN_LINE:
        raise BusinessError("발주한 뒤, 다 들어오기 전에만 입고할 수 있어요.")
    if po.deliver_partner_id is not None:
        raise BusinessError("외주처 직납은 외주처가 수령 확인해요.")
    if qty <= 0:
        raise BusinessError("입고 수량은 0보다 커야 해요.")
    on = received_on or clock.today()
    d = Delivery(
        seq=max((x.seq for x in line.deliveries), default=0) + 1,
        qty=qty,
        confirmed_date=on,
        first_confirmed_date=on,
        status="confirmed",
    )
    line.deliveries.append(d)
    db.flush()
    lot = mat.receive(db, d, qty, location_id, on)
    if line.status == "done":
        for x in line.deliveries:
            if x.status in ("confirmed", "shipped"):
                x.status = "cancelled"
    audit.record(
        db,
        "receive_unscheduled",
        "purchase_order",
        po.id,
        summary=f"{po.code} {line.item.code} 일정 없이 입고 {qty:,f}",
    )
    return lot
