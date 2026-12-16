"""부자재·부속품 직접 발주 (12/16, 자재구매).

MRP(수주 확정)가 만드는 발주와 달리 구매 담당이 공급사·품목·수량을 골라 발주서를 만든다.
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
from app.domain.material.models import PurchaseOrder, PurchaseOrderLine, Requirement

CATEGORIES = ("R", "A")  # 부자재 · 부속품
ZERO = Decimal(0)


@dataclass
class LineInput:
    item_id: int
    qty: Decimal
    unit_price: Decimal | None = None  # 비우면 그 공급사 단가 → 기준 단가 → 0
    required_date: date | None = None
    note: str | None = None


def items(db: Session) -> list[Item]:
    """직접 발주할 수 있는 품목: 사용 중인 부자재·부속품."""
    return list(
        db.scalars(
            select(Item)
            .where(Item.category.in_(CATEGORIES), Item.is_active.is_(True))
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
    db: Session, partner_id: int | None, rows: list[LineInput], note: str | None = None
) -> PurchaseOrder:
    """발주서 (작성 상태). 같은 품목을 여러 줄 넣어도 된다 (요청 입고일이 다르면)."""
    partner = db.get(Partner, partner_id) if partner_id else None
    if partner is None or partner.kind not in md_rules.SUPPLIER_KINDS or not partner.is_active:
        raise BusinessError("공급사를 골라 주세요.")
    if not rows:
        raise BusinessError("발주할 품목을 한 줄 이상 넣어 주세요.")
    po = PurchaseOrder(
        code=numbering.next_number(db, "purchase_order"),
        partner_id=partner.id,
        status="draft",
        ship_to=mat.ship_to_text(None),
        note=note or "부자재·부속품 발주",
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
        raise BusinessError("수주·Job 소요로 만든 줄은 뺄 수 없어요.", "수량을 고쳐 주세요.")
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
