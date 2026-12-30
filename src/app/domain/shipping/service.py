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

from app.core import audit, clock, notify, numbering
from app.core.auth.service import users_with_permission
from app.core.errors import BusinessError, NotFoundError
from app.domain.costing import period
from app.domain.costing import service as costing
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item, Partner, ProductComponent
from app.domain.masterdata.sheet_size import SheetSize
from app.domain.material.models import StockLot
from app.domain.mes.models import LotMove, PieceLot
from app.domain.production.models import Job
from app.domain.sales import prep
from app.domain.sales.models import (
    ChangeCost,
    SalesOrder,
    SalesOrderLine,
)
from app.domain.shipping.models import Shipment, ShipmentCharge, ShipmentLine, ShipmentPick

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


def free_qty(db: Session, lot: StockLot) -> Decimal:
    """Lot에서 아직 출하 지시가 잡지 않은 수량."""
    return lot.qty - _picked_draft(db, lot.id)


def free_lots(
    db: Session,
    item_id: int,
    exclude: int | None = None,
    partner_id: int | None = None,
    order_line_id: int | None = None,
) -> list[tuple[StockLot, Decimal]]:
    """출하에 쓸 수 있는 Lot과 남은 수량 (다른 출하 지시가 잡은 수량 제외), 먼저 만든 순.

    partner_id가 없으면 사내 재고만, 있으면 그 외주처에 있는 재고만 (고객 직납, 16.1 ③).
    order_line_id가 있으면 그 고객 발주 라인 몫으로 만든 Lot을 앞에 둔다 (12/23).
    """
    where = (
        StockLot.holder_partner_id.is_(None)
        if partner_id is None
        else StockLot.holder_partner_id == partner_id
    )
    out = []
    for lot in db.scalars(
        select(StockLot)
        .where(StockLot.item_id == item_id, StockLot.qty > 0, where)
        .order_by(StockLot.received_on.nulls_last(), StockLot.id)
    ):
        free = lot.qty - _picked_draft(db, lot.id, exclude)
        if free > 0:
            out.append((lot, free))
    if order_line_id is not None:
        own = _line_lot_nos(db, order_line_id)
        out.sort(key=lambda x: x[0].lot_no not in own)  # 안정 정렬: 그 안에서는 먼저 만든 순
    return out


def _line_lot_nos(db: Session, order_line_id: int) -> set[str]:
    """그 고객 발주 라인 몫으로 만든 완제품 Lot 번호 (= 생산 Lot 코드)."""
    return set(db.scalars(select(PieceLot.code).where(PieceLot.order_line_id == order_line_id)))


def made_for_line(db: Session, line: SalesOrderLine, exclude: int | None = None) -> Decimal:
    """그 고객 발주 라인 몫으로 만들어 아직 출하 지시가 잡지 않은 사내 재고 (초과 생산분 포함)."""
    own = _line_lot_nos(db, line.id)
    return sum((f for lot, f in free_lots(db, line.item_id, exclude) if lot.lot_no in own), ZERO)


# ================================================================ 출하 대기


@dataclass
class ReadyLine:
    line: SalesOrderLine
    order: SalesOrder
    shipped: Decimal  # 확정 출하
    planned: Decimal  # 출하 지시(작성) 포함
    stock: Decimal  # 출하 가능 재고 (다른 지시 제외)
    made: Decimal = ZERO  # 그 중 이 라인 몫으로 만든 재고 (초과 생산분 포함)

    @property
    def remaining(self) -> Decimal:
        return max(self.line.qty - self.planned, ZERO)

    @property
    def can_ship(self) -> Decimal:
        """이번 출하 기본값 (12/23): 이 라인 몫으로 만든 재고는 초과분까지 다 내보낸다.
        그 밖의 재고는 남은 수량까지. 남은 수량을 넘는 몫은 거래명세서에 무상으로 적힌다."""
        return max(min(self.remaining, self.stock), self.made)


def ready_lines(db: Session) -> list[ReadyLine]:
    """출하 대기: 확정 고객 발주의 판매 라인 중 남은 수량이
    있는 것, 완제품 재고가 있는 것을 위로."""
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
            made_for_line(db, line),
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
    partner_id: int | None = None,
) -> Shipment:
    """출하 지시: 라인별 수량만큼 완제품 Lot을 먼저 만든 순으로 할당한다.

    partner_id = 외주처 직납: 그 외주처에 있는 재고에서 할당한다."""
    if order.status != "confirmed":
        raise BusinessError("확정된 고객 발주만 출하할 수 있어요.")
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
        ship_to=ship_to or md.delivery_to(db, order.customer)[0],
        vehicle=vehicle,
        note=note,
        direct_partner_id=partner_id,
    )
    db.add(sh)
    db.flush()
    lines = {ln.id: ln for ln in order.lines}
    for seq, (line_id, qty) in enumerate(qtys.items(), start=1):
        ol = lines.get(line_id)
        if ol is None or ol.demand_kind != "order":
            raise NotFoundError("고객 발주 라인을 찾을 수 없어요.")
        # 고객 발주 수량을 넘는 몫은 무상으로 먼저 채운다. 영업이 확정 전에 고친다 (변경 검토 3.8)
        left = max(ol.qty - shipped_qty(db, ol.id, with_draft=True), ZERO)
        billed = min(qty, left)
        sl = ShipmentLine(
            seq=seq * 10,
            order_line_id=ol.id,
            item_id=ol.item_id,
            qty=billed,
            free_qty=qty - billed,
            unit_price=ol.unit_price,
            amount=costing.won(billed * ol.unit_price),
        )
        _pick(db, sh, sl, ol, qty)
        sh.lines.append(sl)
    db.flush()
    audit.record(db, "create", "shipment", sh.id, summary=f"{sh.code} {order.code}")
    add_prep_charges(db, sh)
    return sh


def unbilled_prep(db: Session, order_id: int) -> list[prep.Due]:
    """아직 거래명세표에 넣지 않은 별도 청구 준비비 (12/24)."""
    order = db.get(SalesOrder, order_id)
    return prep.unbilled(db, order.lines) if order else []


def add_prep_charges(db: Session, sh: Shipment) -> list[ShipmentCharge]:
    """출하 지시를 만들면 아직 청구하지 않은 별도 청구 준비비를 개발비 줄로 넣는다 (12/24).
    영업은 확인만 하고 뺄 수 있다 (빼면 다음 출하 명세서에 다시 들어간다)."""
    return [
        add_charge(db, sh, "개발비", due.amount, prep_due=due)
        for due in unbilled_prep(db, sh.order_id)
    ]


def _pick(
    db: Session,
    sh: Shipment,
    sl: ShipmentLine,
    ol: SalesOrderLine,
    qty: Decimal,
    loaded: dict[int, Any] | None = None,
) -> None:
    """나가는 수량만큼 Lot 할당: 이 라인 몫으로 만든 Lot 먼저, 그다음 먼저 만든 순."""
    need = qty
    for lot, free in free_lots(
        db, ol.item_id, exclude=sh.id, partner_id=sh.direct_partner_id, order_line_id=ol.id
    ):
        take = min(free, need)
        sl.picks.append(
            ShipmentPick(stock_lot_id=lot.id, qty=take, loaded_at=(loaded or {}).get(lot.id))
        )
        need -= take
        if need <= 0:
            break
    if need > 0:
        where = "외주처 보관 " if sh.direct_partner_id else ""
        raise BusinessError(f"{ol.item.name}: {where}완제품 재고가 {need:,.0f}EA 모자라요.")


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


# ============================================= 별도 포장 구성품·부속품 (12/24 결정 4, 12/25)


@dataclass
class SeparatePart:
    """출하 줄의 별도 포장 구성품·부속품: 완제품과 같이 실어 보내고 출하 확정 때 재고 차감."""

    line: ShipmentLine
    comp: ProductComponent
    need: Decimal  # 출하 수량(무상 포함) × 개수
    on_hand: Decimal  # 사내 재고 (다른 출하 지시가 잡은 몫 빼고)
    taken: Decimal  # 출하 확정 때 차감한 수량

    @property
    def short(self) -> Decimal:
        done = self.taken if self.taken else min(self.need, self.on_hand)
        return max(self.need - done, ZERO)


def in_house_stock(db: Session, item_id: int) -> Decimal:
    """출하에 쓸 수 있는 사내 재고 (다른 출하 지시가 잡은 몫 빼고)."""
    return sum((f for _, f in free_lots(db, item_id)), ZERO)


def separate_parts(db: Session, sh: Shipment) -> list[SeparatePart]:
    out = []
    for sl in sh.lines:
        for comp in md.separate_components(db, sl.item_id):
            need = (sl.qty + (sl.free_qty or ZERO)) * comp.qty
            taken = sum((p.qty for p in sl.picks if p.lot.item_id == comp.child_item_id), ZERO)
            on_hand = in_house_stock(db, comp.child_item_id)
            out.append(SeparatePart(sl, comp, need, on_hand, taken))
    return out


def _take_separate(db: Session, sh: Shipment, sl: ShipmentLine) -> tuple[Decimal, list[str]]:
    """출하 확정: 별도 포장 구성품·부속품을 사내 재고에서 먼저 들어온 순으로 차감한다.
    모자라면 있는 만큼 차감하고 알린다 (출하는 막지 않는다). 쓴 Lot은 출하 줄의 Lot으로 남긴다."""
    cost, short = ZERO, []
    for comp in md.separate_components(db, sl.item_id):
        left = (sl.qty + (sl.free_qty or ZERO)) * comp.qty
        for lot, free in free_lots(db, comp.child_item_id):
            if left <= 0:
                break
            take = min(free, left)
            lot.qty -= take
            left -= take
            cost += take * _lot_cost(db, lot)
            sl.picks.append(
                ShipmentPick(stock_lot_id=lot.id, qty=take, loaded_at=clock.now(), lot=lot)
            )
        if left > 0:
            child = comp.child
            short.append(f"{child.name} {left:,.0f}{child.base_unit} 모자람")
    return cost, short


def confirm(db: Session, sh: Shipment, user_id: int | None) -> list[str]:
    """출하 확정 = 매출 확정: Lot 차감, 매출 원가, 고객 발주 라인 출하 완료, 거래명세서 발행.
    별도 포장 구성품·부속품도 차감한다 (모자라면 있는 만큼, 모자란 것을 돌려준다)."""
    if sh.status != "draft":
        raise BusinessError("출하 지시 상태에서만 확정할 수 있어요.")
    period.ensure_open(db, sh.ship_date, "출하 확정")
    if sh.direct_partner_id and not (sh.receiver_name or sh.proof_file_id):
        raise BusinessError("외주처 직납은 인수 증빙(인수자 또는 사진)이 있어야 확정해요.")
    left = [p.lot.lot_no for sl in sh.lines for p in sl.picks if p.loaded_at is None]
    if left:
        raise BusinessError(f"적재 스캔하지 않은 Lot이 있어요: {', '.join(left[:3])}")
    shorts: list[str] = []
    for sl in sh.lines:
        cost = ZERO
        for p in sl.picks:
            if p.lot.qty < p.qty:
                raise BusinessError(f"Lot {p.lot.lot_no} 재고가 모자라요.")
            p.lot.qty -= p.qty
            cost += p.qty * _lot_cost(db, p.lot)
        part_cost, short = _take_separate(db, sh, sl)
        shorts += short
        sl.cost_amount = costing.won(cost + part_cost)
        ol = db.get(SalesOrderLine, sl.order_line_id)
        assert ol is not None
        if shipped_qty(db, ol.id) + sl.qty >= ol.qty:
            ol.status = "shipped"
    sh.status, sh.confirmed_at, sh.confirmed_by = "confirmed", clock.now(), user_id
    db.flush()
    extra = f" (별도 포장 {', '.join(shorts)})" if shorts else ""
    audit.record(
        db, "confirm", "shipment", sh.id, summary=f"{sh.code} 매출 {sh.supply:,.0f}원{extra}"
    )
    return shorts


# ============================================= 거래명세표: 무상 수량·품목 없는 줄 (변경 검토 3.8)


def _draft(sh: Shipment) -> None:
    if sh.status != "draft":
        raise BusinessError("거래명세표 항목은 출하 확정 전에만 고칠 수 있어요.")


def set_free(db: Session, sh: Shipment, line_id: int, free: Decimal) -> ShipmentLine:
    """영업이 납품수량·무상을 나눈다. 나가는 수량(합)은 그대로, 금액 = 납품수량 × 단가."""
    _draft(sh)
    sl = next((x for x in sh.lines if x.id == line_id), None)
    if sl is None:
        raise NotFoundError("출하 라인을 찾을 수 없어요.")
    total = sl.total_qty
    if free < 0 or free > total:
        raise BusinessError(f"무상 수량은 0 ~ {total:,.0f}EA 사이로 넣어 주세요.")
    before = (sl.qty, sl.free_qty)
    sl.qty, sl.free_qty = total - free, free
    sl.amount = costing.won(sl.qty * sl.unit_price)
    db.flush()
    audit.record(
        db,
        "invoice_free",
        "shipment",
        sh.id,
        summary=f"{sh.code} {sl.item.name} 납품 {before[0]:,.0f} → {sl.qty:,.0f}EA, "
        f"무상 {before[1]:,.0f} → {sl.free_qty:,.0f}EA",
    )
    return sl


def set_qty(db: Session, sh: Shipment, line_id: int, total: Decimal) -> ShipmentLine:
    """실제로 나가는 수량을 고친다 (12/23): Lot을 다시 할당하고, 거래명세서는 그 수량 기준
    납품수량(고객 발주 남은 수량까지) + 무상(넘는 몫)으로 다시
    나눈다. 적재한 Lot은 적재 표시 유지."""
    _draft(sh)
    sl = next((x for x in sh.lines if x.id == line_id), None)
    if sl is None:
        raise NotFoundError("출하 라인을 찾을 수 없어요.")
    if total <= 0:
        raise BusinessError("출하 수량을 넣어 주세요. 내보내지 않으면 출하 지시를 취소해요.")
    ol = db.get(SalesOrderLine, sl.order_line_id)
    assert ol is not None
    before = sl.total_qty
    loaded = {p.stock_lot_id: p.loaded_at for p in sl.picks if p.loaded_at}
    sl.picks.clear()
    db.flush()
    _pick(db, sh, sl, ol, total, loaded)
    left = max(ol.qty - (shipped_qty(db, ol.id, with_draft=True) - sl.qty), ZERO)
    sl.qty = min(total, left)
    sl.free_qty = total - sl.qty
    sl.amount = costing.won(sl.qty * sl.unit_price)
    db.flush()
    audit.record(
        db,
        "ship_qty",
        "shipment",
        sh.id,
        summary=f"{sh.code} {sl.item.name} 출하 {before:,.0f} → {total:,.0f}EA "
        f"(납품 {sl.qty:,.0f} · 무상 {sl.free_qty:,.0f})",
    )
    return sl


def unbilled_costs(db: Session, order_id: int) -> list[ChangeCost]:
    """아직 거래명세표에 넣지 않은 고객 청구 변경 비용 (3.6)."""
    return list(
        db.scalars(
            select(ChangeCost)
            .outerjoin(ShipmentCharge, ShipmentCharge.change_cost_id == ChangeCost.id)
            .where(
                ChangeCost.order_id == order_id,
                ChangeCost.kind == "charge",
                ShipmentCharge.id.is_(None),
            )
            .order_by(ChangeCost.id)
        )
    )


def add_charge(
    db: Session,
    sh: Shipment,
    description: str,
    amount: Decimal,
    *,
    detail: str | None = None,
    change_cost: ChangeCost | None = None,
    prep_due: prep.Due | None = None,
) -> ShipmentCharge:
    """품목 없는 줄: 개발비(세부 항목: 디자인비·목형비·금형비 등), 또는 고객 청구 변경 비용.
    prep_due를 주면 그 고객 발주 줄의 준비비(별도 청구)를 개발비로 넣는다 (한 번만, 12/24)."""
    _draft(sh)
    if prep_due is not None:
        due = next(
            (
                x
                for x in unbilled_prep(db, sh.order_id)
                if x.line.id == prep_due.line.id and x.kind == prep_due.kind
            ),
            None,
        )
        if due is None:
            raise BusinessError("이 고객 발주에서 청구할 준비비가 아니거나 이미 넣은 준비비예요.")
        description = description or "개발비"
        detail = detail or due.detail
        amount = amount or due.amount
    if change_cost is not None:
        if change_cost.order_id != sh.order_id or change_cost.kind != "charge":
            raise BusinessError("이 고객 발주의 고객 청구 비용이 아니에요.")
        if change_cost not in unbilled_costs(db, sh.order_id):
            raise BusinessError("이미 거래명세표에 넣은 비용이에요.")
        description = description or f"변경 비용 {change_cost.note or ''}".strip()
        amount = amount or change_cost.amount
    description = (description or "").strip()
    if not description:
        raise BusinessError("항목 이름을 넣어 주세요. 예: 개발비")
    if amount <= 0:
        raise BusinessError("금액은 0보다 커야 해요.")
    detail = (detail or "").strip() or None
    if description == "개발비" and detail is None:
        raise BusinessError("개발비는 세부 항목을 적어 주세요. 예: 디자인비, 목형비, 금형비")
    c = ShipmentCharge(
        seq=(max((x.seq for x in sh.charges), default=0) + 10),
        description=description,
        detail=detail,
        amount=costing.won(amount),
        change_cost_id=change_cost.id if change_cost else None,
        order_line_id=prep_due.line.id if prep_due else None,
        prep_kind=prep_due.kind if prep_due else None,
    )
    sh.charges.append(c)
    db.flush()
    audit.record(
        db,
        "invoice_charge",
        "shipment",
        sh.id,
        summary=f"{sh.code} {description}{f' ({detail})' if detail else ''} {amount:,.0f}원",
    )
    return c


def remove_charge(db: Session, sh: Shipment, charge_id: int) -> None:
    _draft(sh)
    c = next((x for x in sh.charges if x.id == charge_id), None)
    if c is None:
        raise NotFoundError("항목을 찾을 수 없어요.")
    sh.charges.remove(c)
    db.flush()
    audit.record(
        db, "invoice_charge_del", "shipment", sh.id, summary=f"{sh.code} {c.description} 삭제"
    )


# ======================================================== 외주처 → 고객 직납 (16.1 ③, 17.4, 18장)


def direct_ship(
    db: Session, partner_id: int, lot: StockLot, qty: Decimal, *, note: str | None = None
) -> Shipment:
    """외주사가 포털에서 고객 직납 출고: 보관 중인 완제품으로 출하 지시를 만들고 적재까지."""
    if lot.holder_partner_id != partner_id:
        raise NotFoundError("재고를 찾을 수 없어요.")
    piece = db.scalar(select(PieceLot).where(PieceLot.code == lot.lot_no))
    line = db.get(SalesOrderLine, piece.order_line_id) if piece and piece.order_line_id else None
    if line is None or line.demand_kind != "order":
        raise BusinessError("고객 발주에 바로 납품하는 품목이 아니에요. 사내로 보내 주세요.")
    if qty <= 0 or qty > free_qty(db, lot):
        raise BusinessError("보낼 수량을 확인해 주세요.")
    order = db.get(SalesOrder, line.order_id)
    assert order is not None
    sh = create_shipment(
        db, order, {line.id: qty}, partner_id=partner_id, note=note or "외주처 직납"
    )
    load(db, sh)  # 외주처가 싣고 출발 (스캔 대신 출고 등록)
    audit.record(db, "direct_ship", "shipment", sh.id, summary=f"{sh.code} 직납 출고 {qty:,.0f}EA")
    return sh


def direct_drafts(db: Session, partner_id: int, order_line_ids: list[int]) -> list[Shipment]:
    """외주사가 인수 증빙을 올릴 직납 출고 (작성 상태)."""
    if not order_line_ids:
        return []
    return list(
        db.scalars(
            select(Shipment)
            .join(ShipmentLine, ShipmentLine.shipment_id == Shipment.id)
            .where(
                Shipment.direct_partner_id == partner_id,
                Shipment.status == "draft",
                ShipmentLine.order_line_id.in_(order_line_ids),
            )
            .order_by(Shipment.id)
        ).unique()
    )


def confirm_direct(
    db: Session,
    sh: Shipment,
    partner_id: int | None,
    user_id: int | None,
    *,
    receiver_name: str | None,
    proof_file_id: int | None = None,
) -> list[str]:
    """인수 증빙(인수자 성명 또는 사진) → 출하 확정(매출)·거래명세서. partner_id None = 대리."""
    if sh.direct_partner_id is None or (
        partner_id is not None and sh.direct_partner_id != partner_id
    ):
        raise NotFoundError("출하를 찾을 수 없어요.")
    receiver_name = (receiver_name or "").strip() or None
    if not receiver_name and proof_file_id is None:
        raise BusinessError("인수자 이름이나 인수 사진을 올려 주세요.")
    sh.receiver_name, sh.proof_file_id = receiver_name, proof_file_id
    shorts = confirm(db, sh, user_id)
    ids = users_with_permission(db, "shipping.edit")
    if ids:
        notify.notify(
            db,
            "shipment.direct",
            f"직납 인수 확인 {sh.code}",
            body=f"{sh.direct_partner.name if sh.direct_partner else '외주처'} → 고객, "
            f"인수자 {receiver_name or '사진 증빙'}",
            link=f"/shipping/shipments/{sh.id}",
            entity="shipment",
            entity_id=sh.id,
            user_ids=ids,
        )
    return shorts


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
    groups: dict[tuple[int, SheetSize], list[StockLot]] = defaultdict(list)  # 품목 + 규격
    for lot in db.scalars(
        stmt.order_by(Item.code, StockLot.sheet_length, StockLot.sheet_width, StockLot.id)
    ):
        groups[lot.item_id, lot.size].append(lot)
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
