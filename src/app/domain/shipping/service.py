"""출하 (설계서 18장, 개발 계획 M6): 출하 대기 → 출하 지시(Lot 할당) → 스캔 적재 → 출하 확정.

출하 확정 = 매출 확정. 완제품 Lot 수량을 차감하고 매출 원가(Lot 단가 × 수량)를 남긴다.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import audit, clock, numbering
from app.core.errors import BusinessError, NotFoundError
from app.domain.costing import period
from app.domain.costing import service as costing
from app.domain.masterdata.models import Item, Partner
from app.domain.material.models import StockLot
from app.domain.mes.models import LotMove, PieceLot
from app.domain.production.models import Job
from app.domain.sales.models import SalesOrder, SalesOrderLine
from app.domain.shipping.models import Shipment, ShipmentLine, ShipmentPick

ZERO = Decimal(0)


def get(db: Session, shipment_id: int) -> Shipment:
    sh = db.get(Shipment, shipment_id)
    if sh is None:
        raise NotFoundError("출하를 찾을 수 없어요.")
    return sh


def shipped_qty(db: Session, line_id: int, *, with_draft: bool = False) -> Decimal:
    statuses = ("confirmed", "draft") if with_draft else ("confirmed",)
    return (
        db.scalar(
            select(func.sum(ShipmentLine.qty))
            .join(Shipment, ShipmentLine.shipment_id == Shipment.id)
            .where(ShipmentLine.order_line_id == line_id, Shipment.status.in_(statuses))
        )
        or ZERO
    )


def _picked_draft(db: Session, lot_id: int, exclude: int | None = None) -> Decimal:
    stmt = (
        select(func.sum(ShipmentPick.qty))
        .join(ShipmentLine, ShipmentPick.line_id == ShipmentLine.id)
        .join(Shipment, ShipmentLine.shipment_id == Shipment.id)
        .where(ShipmentPick.stock_lot_id == lot_id, Shipment.status == "draft")
    )
    if exclude is not None:
        stmt = stmt.where(Shipment.id != exclude)
    return db.scalar(stmt) or ZERO


def free_lots(
    db: Session, item_id: int, exclude: int | None = None
) -> list[tuple[StockLot, Decimal]]:
    """출하에 쓸 수 있는 Lot과 남은 수량 (다른 출하 지시가 잡은 수량 제외), 먼저 만든 순."""
    out = []
    for lot in db.scalars(
        select(StockLot)
        .where(StockLot.item_id == item_id, StockLot.qty > 0)
        .order_by(StockLot.received_on.nulls_last(), StockLot.id)
    ):
        free = lot.qty - _picked_draft(db, lot.id, exclude)
        if free > 0:
            out.append((lot, free))
    return out


# ================================================================ 출하 대기


@dataclass
class ReadyLine:
    line: SalesOrderLine
    order: SalesOrder
    shipped: Decimal  # 확정 출하
    planned: Decimal  # 출하 지시(작성) 포함
    stock: Decimal  # 출하 가능 재고 (다른 지시 제외)

    @property
    def remaining(self) -> Decimal:
        return max(self.line.qty - self.planned, ZERO)

    @property
    def can_ship(self) -> Decimal:
        return min(self.remaining, self.stock)


def ready_lines(db: Session) -> list[ReadyLine]:
    """출하 대기: 확정 수주의 판매 라인 중 남은 수량이 있는 것, 완제품 재고가 있는 것을 위로."""
    out = []
    for line, order in db.execute(
        select(SalesOrderLine, SalesOrder)
        .join(SalesOrder, SalesOrderLine.order_id == SalesOrder.id)
        .where(
            SalesOrder.status == "confirmed",
            SalesOrderLine.demand_kind == "order",
            SalesOrderLine.status.notin_(("shipped", "cancelled")),
        )
        .order_by(SalesOrderLine.due_date.nulls_last(), SalesOrder.code, SalesOrderLine.seq)
    ).all():
        r = ReadyLine(
            line,
            order,
            shipped_qty(db, line.id),
            shipped_qty(db, line.id, with_draft=True),
            sum((f for _, f in free_lots(db, line.item_id)), ZERO),
        )
        if r.remaining > 0:
            out.append(r)
    return sorted(out, key=lambda r: r.can_ship <= 0)


# ================================================================ 출하 지시·적재·확정


def create_shipment(
    db: Session,
    order: SalesOrder,
    qtys: dict[int, Decimal],
    *,
    ship_date: date | None = None,
    ship_to: str | None = None,
    vehicle: str | None = None,
    note: str | None = None,
) -> Shipment:
    """출하 지시: 라인별 수량만큼 완제품 Lot을 먼저 만든 순으로 할당한다."""
    if order.status != "confirmed":
        raise BusinessError("확정된 수주만 출하할 수 있어요.")
    qtys = {k: v for k, v in qtys.items() if v and v > 0}
    if not qtys:
        raise BusinessError("출하할 수량을 넣어 주세요.")
    day = ship_date or clock.today()
    sh = Shipment(
        code=numbering.next_number(db, "shipment", date=day),
        order_id=order.id,
        customer_id=order.customer_id,
        ship_date=day,
        status="draft",
        ship_to=ship_to or order.customer.address,
        vehicle=vehicle,
        note=note,
    )
    db.add(sh)
    db.flush()
    lines = {ln.id: ln for ln in order.lines}
    for seq, (line_id, qty) in enumerate(qtys.items(), start=1):
        ol = lines.get(line_id)
        if ol is None or ol.demand_kind != "order":
            raise NotFoundError("수주 라인을 찾을 수 없어요.")
        left = ol.qty - shipped_qty(db, ol.id, with_draft=True)
        if qty > left:
            raise BusinessError(f"{ol.item.name}: 남은 수량 {left:,.0f}EA보다 많아요.")
        sl = ShipmentLine(
            seq=seq * 10,
            order_line_id=ol.id,
            item_id=ol.item_id,
            qty=qty,
            unit_price=ol.unit_price,
            amount=costing.won(qty * ol.unit_price),
        )
        need = qty
        for lot, free in free_lots(db, ol.item_id, exclude=sh.id):
            take = min(free, need)
            sl.picks.append(ShipmentPick(stock_lot_id=lot.id, qty=take))
            need -= take
            if need <= 0:
                break
        if need > 0:
            raise BusinessError(f"{ol.item.name}: 완제품 재고가 {need:,.0f}EA 모자라요.")
        sh.lines.append(sl)
    db.flush()
    audit.record(db, "create", "shipment", sh.id, summary=f"{sh.code} {order.code}")
    return sh


def load(db: Session, sh: Shipment, lot_no: str | None = None) -> int:
    """스캔 적재: Lot 번호가 맞는 할당을 적재로 표시. 번호가 없으면 전부 (스캐너 없을 때)."""
    if sh.status != "draft":
        raise BusinessError("출하 지시 상태에서만 적재할 수 있어요.")
    n = 0
    for sl in sh.lines:
        for p in sl.picks:
            if p.loaded_at is None and (lot_no is None or p.lot.lot_no == lot_no.strip()):
                p.loaded_at = clock.now()
                n += 1
    if lot_no is not None and n == 0:
        raise BusinessError(f"이 출하에 할당한 Lot이 아니에요: {lot_no}")
    return n


def _lot_cost(db: Session, lot: StockLot) -> Decimal:
    if lot.unit_cost is not None:
        return lot.unit_cost
    piece = db.scalar(select(PieceLot).where(PieceLot.code == lot.lot_no))
    if piece is not None:
        job = db.get(Job, piece.job_id)
        assert job is not None
        ic = next((i for i in costing.job_cost(db, job).items if i.piece is piece), None)
        if ic is not None:
            return ic.unit_cost
    return costing.lot_unit_cost(db, None, lot.item)


def confirm(db: Session, sh: Shipment, user_id: int | None) -> None:
    """출하 확정 = 매출 확정: Lot 차감, 매출 원가, 수주 라인 출하 완료, 거래명세서 발행."""
    if sh.status != "draft":
        raise BusinessError("출하 지시 상태에서만 확정할 수 있어요.")
    period.ensure_open(db, sh.ship_date, "출하 확정")
    left = [p.lot.lot_no for sl in sh.lines for p in sl.picks if p.loaded_at is None]
    if left:
        raise BusinessError(f"적재 스캔하지 않은 Lot이 있어요: {', '.join(left[:3])}")
    for sl in sh.lines:
        cost = ZERO
        for p in sl.picks:
            if p.lot.qty < p.qty:
                raise BusinessError(f"Lot {p.lot.lot_no} 재고가 모자라요.")
            p.lot.qty -= p.qty
            cost += p.qty * _lot_cost(db, p.lot)
        sl.cost_amount = costing.won(cost)
        ol = db.get(SalesOrderLine, sl.order_line_id)
        assert ol is not None
        if shipped_qty(db, ol.id) + sl.qty >= ol.qty:
            ol.status = "shipped"
    sh.status, sh.confirmed_at, sh.confirmed_by = "confirmed", clock.now(), user_id
    db.flush()
    audit.record(
        db,
        "confirm",
        "shipment",
        sh.id,
        summary=f"{sh.code} 매출 {sum((sl.amount for sl in sh.lines), ZERO):,.0f}원",
    )


def cancel(db: Session, sh: Shipment) -> None:
    if sh.status != "draft":
        raise BusinessError("확정한 출하는 취소할 수 없어요 (반품은 보완 단계).")
    sh.status = "cancelled"
    audit.record(db, "cancel", "shipment", sh.id, summary=sh.code)


def update_header(db: Session, sh: Shipment, values: dict[str, Any]) -> None:
    if sh.status != "draft":
        raise BusinessError("출하 지시 상태에서만 고칠 수 있어요.")
    for k in ("ship_to", "vehicle", "note"):
        if k in values:
            setattr(sh, k, (values[k] or "").strip() or None)
    if values.get("ship_date"):
        sh.ship_date = values["ship_date"]


# ================================================================ 재고 조회 (사내·외주처)


@dataclass
class StockRow:
    item: Item
    qty: Decimal
    value: Decimal
    lots: list[StockLot]


@dataclass
class WipRow:
    code: str  # Job 또는 개체 Lot
    job: Job
    qty: Decimal
    unit: str
    partner: Partner | None  # None = 사내
    moving: LotMove | None


def stock(db: Session, category: str | None = None, q: str | None = None) -> list[StockRow]:
    stmt = select(StockLot).join(Item, StockLot.item_id == Item.id).where(StockLot.qty > 0)
    if category:
        stmt = stmt.where(Item.category == category)
    if q:
        stmt = stmt.where(Item.name.ilike(f"%{q}%") | Item.code.ilike(f"%{q}%"))
    groups: dict[int, list[StockLot]] = defaultdict(list)
    for lot in db.scalars(stmt.order_by(Item.code, StockLot.id)):
        groups[lot.item_id].append(lot)
    out = []
    for lots in groups.values():
        qty = sum((x.qty for x in lots), ZERO)
        value = sum((x.qty * _lot_cost(db, x) for x in lots), ZERO)
        out.append(StockRow(lots[0].item, qty, costing.won(value), lots))
    return out


def wip(db: Session) -> list[WipRow]:
    """재공: Split 전 Job(매)과 개체 Lot(EA)이 지금 어디 있는지. 이동 중이면 표시."""
    out = []
    for job in db.scalars(
        select(Job).where(Job.status == "running", Job.wip_qty.is_not(None))
    ).unique():
        mv = db.scalar(
            select(LotMove).where(
                LotMove.job_id == job.id,
                LotMove.piece_lot_id.is_(None),
                LotMove.status == "shipped",
            )
        )
        partner = db.get(Partner, job.wip_partner_id) if job.wip_partner_id else None
        out.append(WipRow(job.code, job, job.wip_qty or ZERO, "SHT", partner, mv))
    for p in db.scalars(select(PieceLot).where(PieceLot.status == "wip")):
        job = db.get(Job, p.job_id)
        assert job is not None
        mv = db.scalar(
            select(LotMove).where(LotMove.piece_lot_id == p.id, LotMove.status == "shipped")
        )
        partner = db.get(Partner, p.holder_partner_id) if p.holder_partner_id else None
        out.append(WipRow(p.code, job, p.qty, "EA", partner, mv))
    return out
