"""구매 완제품 (변경 검토 2.2·3.2): 페트 박스처럼 사서 파는 완제품.

판 구성·생산 확정 없이 고객 발주(1차 확정) → 영업 구매 발주 → 입고(생산) → 출하.
- 발주는 영업이 한다. 공급사·단가는 품목의 자재 단가를 기본값으로 쓴다.
- 입고하면 그 고객 재고 Lot이 되고, 받은 수량이 고객 발주 수량을 채우면 라인이 '생산 완료'가 된다.
- 출하는 다른 완제품과 같다 (출하 대기 → 출하 지시 → 확정).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit, notify, numbering
from app.core.auth.service import users_with_permission
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata.models import Partner
from app.domain.material import service as material
from app.domain.material.models import PurchaseOrder, PurchaseOrderLine, StockLot
from app.domain.sales import permissions as perm
from app.domain.sales import service as svc
from app.domain.sales.models import SalesOrder, SalesOrderLine

ZERO = Decimal(0)
OPEN = ("cancelled", "rejected")


@dataclass
class BuyStatus:
    """고객 발주 라인의 구매 발주 현황."""

    lines: list[tuple[PurchaseOrder, PurchaseOrderLine]] = field(default_factory=list)

    @property
    def ordered(self) -> Decimal:
        return sum((pl.qty for _, pl in self.lines if pl.status not in OPEN), ZERO)

    @property
    def received(self) -> Decimal:
        return sum((d.received_qty or ZERO for _, pl in self.lines for d in pl.deliveries), ZERO)


def status(db: Session, ln: SalesOrderLine) -> BuyStatus:
    rows = db.execute(
        select(PurchaseOrder, PurchaseOrderLine)
        .join(PurchaseOrderLine, PurchaseOrderLine.po_id == PurchaseOrder.id)
        .where(PurchaseOrderLine.order_line_id == ln.id)
        .order_by(PurchaseOrder.id)
    ).all()
    return BuyStatus([(po, pl) for po, pl in rows])


def defaults(db: Session, ln: SalesOrderLine) -> tuple[int | None, Decimal, Decimal]:
    """(공급사, 단가, 남은 발주 수량): 품목의 현재 자재 단가에서."""
    sp = material.supplier_price(db, ln.item)
    left = max(ln.qty - status(db, ln).ordered, ZERO)
    return (sp[0], sp[1], left) if sp else (None, ZERO, left)


def purchase(
    db: Session,
    o: SalesOrder,
    ln: SalesOrderLine,
    *,
    partner_id: int | None,
    qty: Decimal,
    unit_price: Decimal | None = None,
    required_date: date | None = None,
) -> PurchaseOrder:
    """영업 구매 발주: 발주서를 만들어 바로 보낸다 (공급사 포털·알림은 일반 발주와 같다)."""
    if ln.order_id != o.id or not svc.bought_product(ln):
        raise NotFoundError("구매 완제품 라인이 아니에요.")
    if o.status != "confirmed" or ln.status in ("shipped", "cancelled"):
        raise BusinessError("1차 확정한 고객 발주의 진행 중인 라인만 발주할 수 있어요.")
    if qty <= 0:
        raise BusinessError("발주 수량은 0보다 커야 해요.")
    partner = db.get(Partner, partner_id) if partner_id else None
    if partner is None or partner.kind not in md_rules.SUPPLIER_KINDS or not partner.is_active:
        raise BusinessError("공급사를 골라 주세요.")
    sp = material.supplier_price(db, ln.item)
    price = unit_price if unit_price is not None else (sp[1] if sp else ZERO)
    po = PurchaseOrder(
        code=numbering.next_number(db, "purchase_order"),
        partner_id=partner.id,
        status="draft",
        ship_to=material.ship_to_text(None),
        note=f"구매 완제품 · 고객 발주 {o.code}",
    )
    db.add(po)
    db.flush()
    po.lines.append(
        PurchaseOrderLine(
            seq=10,
            item_id=ln.item_id,
            order_line_id=ln.id,
            qty=qty,
            unit_code=ln.item.base_unit,
            unit_price=price,
            required_date=required_date or ln.due_date or o.due_date,
            status="draft",
        )
    )
    db.flush()
    audit.record(db, "create", "purchase_order", po.id, summary=f"{po.code} 구매 완제품 {o.code}")
    material.send_po(db, po)
    if ln.status in ("registered", "confirmed"):
        ln.status = "preparing"
    audit.record(
        db,
        "purchase",
        "sales_order",
        o.id,
        summary=f"{o.code} {ln.item.code} 구매 발주 {po.code} {qty:,.0f}{ln.item.base_unit}",
    )
    return po


def _received(db: Session, pl: PurchaseOrderLine, lot: StockLot) -> None:
    """입고 → 그 고객 재고로, 다 받으면 라인 '생산 완료'(출하 가능), 담당 영업에게 알림."""
    if pl.order_line_id is None:
        return
    ln = db.get(SalesOrderLine, pl.order_line_id)
    o = db.get(SalesOrder, ln.order_id) if ln else None
    if ln is None or o is None:
        return
    lot.customer_id = o.customer_id
    got = status(db, ln).received
    if got >= ln.qty and ln.status not in ("shipped", "cancelled"):
        ln.status = "produced"
    db.flush()
    ids = sorted({x for x in (o.created_by, o.confirmed_by) if x}) or users_with_permission(
        db, perm.ORDER_EDIT
    )
    notify.notify(
        db,
        "order.bought_received",
        f"구매 완제품 입고 {o.code}",
        body=f"{ln.item.name} {lot.qty:,.0f}{ln.item.base_unit} 입고 "
        f"(누계 {got:,.0f} / 고객 발주 {ln.qty:,.0f}). 출하할 수 있어요.",
        link=f"/sales/orders/{o.id}",
        entity="sales_order",
        entity_id=o.id,
        user_ids=ids,
    )


if _received not in material.RECEIVED_HOOKS:
    material.RECEIVED_HOOKS.append(_received)
