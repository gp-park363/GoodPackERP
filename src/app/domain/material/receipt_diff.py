"""입고 수량 차이 처리 (12/22).

납품 일정 수량과 다르게 입고하면(수량 부족·초과·입고 검사 불합격) 그 일정은 '차이 처리 필요'로
남는다. 발주 담당이 셋 중 하나로 처리한다.

- 종료: 들어온 만큼으로 끝낸다. 더 받을 일정이 없으면 발주 줄은 입고 완료.
- 추가 요청: 모자란 수량을 같은 발주 줄의 새 납품 일정(확약 요청)으로 공급사에 요청한다.
  공급사가 포털에서 확약일을 넣으면(전화면 대리 입력) 확약 → 출하 통지 → 입고로 이어진다.
- 반려: 이번 입고 전체를 거부한다. 입고한 Lot을 지우고(쓰기 전에만), 같은 수량을 다시 요청한다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import audit, clock, notify
from app.core.errors import BusinessError
from app.domain.costing import period
from app.domain.material import rules
from app.domain.material import service as mat
from app.domain.material.models import (
    Delivery,
    PurchaseOrder,
    PurchaseOrderLine,
    StockLot,
    StockMove,
)

ZERO = Decimal(0)


def diff_qty(d: Delivery) -> Decimal:
    """받은 수량(합격) − 납품 일정 수량. 음수 = 덜 들어옴, 양수 = 더 들어옴."""
    return (d.received_qty or ZERO) - d.qty


def diff_text(d: Delivery, unit: str = "") -> str:
    n = diff_qty(d)
    if n == 0:
        return ""
    return f"{abs(n):,.0f}{unit} {'덜' if n < 0 else '더'} 들어옴"


@dataclass
class OpenDiff:
    po: PurchaseOrder
    line: PurchaseOrderLine
    delivery: Delivery


def open_diffs(db: Session, *, po_id: int | None = None) -> list[OpenDiff]:
    """차이 처리가 필요한 입고 (입고 화면·발주서 화면)."""
    stmt = (
        select(Delivery, PurchaseOrderLine, PurchaseOrder)
        .join(PurchaseOrderLine, PurchaseOrderLine.id == Delivery.line_id)
        .join(PurchaseOrder, PurchaseOrder.id == PurchaseOrderLine.po_id)
        .where(Delivery.diff_action == "open")
        .order_by(Delivery.received_on, Delivery.id)
    )
    if po_id is not None:
        stmt = stmt.where(PurchaseOrder.id == po_id)
    return [OpenDiff(po, ln, d) for d, ln, po in db.execute(stmt).all()]


def _open(d: Delivery) -> None:
    if d.status != "received" or d.diff_action != "open":
        raise BusinessError("차이 처리할 입고가 아니에요.", "이미 처리했거나 수량이 같아요.")


def _after(db: Session, po: PurchaseOrder, line: PurchaseOrderLine) -> None:
    mat.refresh_line_status(po, line)
    db.flush()
    mat.refresh_jobs_for(db, [line])


def _next_seq(line: PurchaseOrderLine) -> int:
    return max((x.seq for x in line.deliveries), default=0) + 1


def _tell_supplier(db: Session, po: PurchaseOrder, kind: str, title: str, body: str) -> None:
    notify.notify(
        db,
        kind,
        title,
        body=body,
        link=f"/po/{po.id}",
        entity="purchase_order",
        entity_id=po.id,
        partner_ids=[po.partner_id],
    )


def close(
    db: Session,
    po: PurchaseOrder,
    line: PurchaseOrderLine,
    d: Delivery,
    actor: mat.Actor,
    note: str | None = None,
) -> None:
    """종료: 들어온 만큼으로 끝낸다 (덜 들어온 것은 더 받지 않고, 더 들어온 것은 받아 둔다)."""
    _open(d)
    d.diff_action, d.diff_note = "closed", (note or "").strip() or None
    text = diff_text(d, line.unit_code)
    mat._history(line, actor, "close", f"{d.seq}차 {text} → 종료", d.diff_note)
    audit.record(
        db, "receipt_close", "purchase_order", po.id, summary=f"{po.code} {d.seq}차 {text} 종료"
    )
    _after(db, po, line)


def _request(
    db: Session,
    line: PurchaseOrderLine,
    of: Delivery,
    qty: Decimal,
    want: date | None,
) -> Delivery:
    """같은 발주 줄에 확약 요청 일정 (공급사가 확약일을 넣는다). 날짜는 희망일."""
    on = want or line.required_date or clock.today()
    new = Delivery(
        seq=_next_seq(line),
        qty=qty,
        confirmed_date=on,
        first_confirmed_date=on,
        status="requested",
        request_of_id=of.id,
    )
    line.deliveries.append(new)
    db.flush()
    return new


def request_more(
    db: Session,
    po: PurchaseOrder,
    line: PurchaseOrderLine,
    d: Delivery,
    actor: mat.Actor,
    *,
    qty: Decimal | None = None,
    want: date | None = None,
    note: str | None = None,
) -> Delivery:
    """추가 요청: 모자란 수량(기본)을 같은 발주에 다시 요청한다 → 공급사 확약 → 출하 → 입고."""
    _open(d)
    short = -diff_qty(d)
    if short <= 0:
        raise BusinessError("더 들어온 입고는 추가 요청할 수 없어요.", "종료나 반려로 처리해요.")
    qty = qty if qty is not None else short
    if qty <= 0:
        raise BusinessError("요청 수량은 0보다 커야 해요.")
    d.diff_action, d.diff_note = "more", (note or "").strip() or None
    new = _request(db, line, d, qty, want)
    unit = line.unit_code
    mat._history(
        line,
        actor,
        "more",
        f"{d.seq}차 {diff_text(d, unit)} → {new.seq}차 {qty:,.0f}{unit} 추가 요청"
        f" (희망 {new.confirmed_date:%m/%d})",
        d.diff_note,
    )
    audit.record(
        db,
        "receipt_more",
        "purchase_order",
        po.id,
        summary=f"{po.code} {mat.coded(line)} {qty:,.0f} 추가 요청",
    )
    _tell_supplier(
        db,
        po,
        "po.more",
        f"추가 납품 요청 {po.code}",
        f"{mat.named(line)} {qty:,.0f}{unit} (희망 {new.confirmed_date:%m/%d}). "
        "납품할 날짜를 확약해 주세요.",
    )
    _after(db, po, line)
    return new


def _lot_unused(db: Session, lot: StockLot, received: Decimal) -> bool:
    moved = db.scalar(select(func.count()).select_from(StockMove).where(StockMove.lot_id == lot.id))
    from app.domain.mes.models import LotUsage

    used = db.scalar(
        select(func.count()).select_from(LotUsage).where(LotUsage.stock_lot_id == lot.id)
    )
    return not moved and not used and lot.qty == received


def returnable(db: Session, d: Delivery) -> bool:
    """반려할 수 있는 입고: 입고됐고 차이 처리(종료·추가 요청) 전, Lot을 쓰거나 옮기기 전."""
    if d.status != "received" or d.diff_action not in (None, "open"):
        return False
    lots = list(db.scalars(select(StockLot).where(StockLot.delivery_id == d.id)))
    received = d.received_qty or ZERO
    return bool(lots) and all(_lot_unused(db, lot, received) for lot in lots)


def refuse(
    db: Session,
    po: PurchaseOrder,
    line: PurchaseOrderLine,
    d: Delivery,
    actor: mat.Actor,
    reason: str | None,
    *,
    want: date | None = None,
) -> Delivery:
    """전량 거부 (12/23): 들어온 물건을 입고하지 않고 그대로 돌려보낸다. Lot은 생기지 않고,
    같은 수량을 다시 요청한다 (공급사 확약 → 출하 → 입고)."""
    if d not in line.deliveries or d.status not in ("confirmed", "shipped"):
        raise BusinessError("입고 예정인 납품만 거부할 수 있어요.")
    reason = (reason or "").strip() or None
    if not reason:
        raise BusinessError("거부 사유를 넣어 주세요.")
    period.ensure_open(db, clock.today(), "입고 거부")
    d.status, d.received_qty, d.received_on = "returned", ZERO, clock.today()
    d.diff_action, d.diff_note = "returned", reason
    new = _request(db, line, d, d.qty, want)
    unit = line.unit_code
    mat._history(
        line,
        actor,
        "return",  # 이력 구분은 입고 반려 (요약에 전량 거부)
        f"{d.seq}차 {d.qty:,.0f}{unit} 전량 거부 → {new.seq}차 다시 요청",
        reason,
    )
    audit.record(
        db,
        "receipt_refuse",
        "purchase_order",
        po.id,
        summary=f"{po.code} {mat.coded(line)} {d.seq}차 전량 거부: {reason}",
    )
    _tell_supplier(
        db,
        po,
        "po.return",
        f"입고 거부 {po.code}",
        f"{mat.named(line)} {d.qty:,.0f}{unit} 전량 거부: {reason}. "
        "다시 납품할 날짜를 확약해 주세요.",
    )
    _after(db, po, line)
    return new


def return_delivery(
    db: Session,
    po: PurchaseOrder,
    line: PurchaseOrderLine,
    d: Delivery,
    actor: mat.Actor,
    reason: str | None,
    *,
    want: date | None = None,
) -> Delivery:
    """반려: 이번 입고 전체를 거부한다. Lot을 지우고 같은 수량(일정 수량)을 다시 요청한다.
    수량 차이가 있을 때뿐 아니라, 수량대로 들어왔어도 품질 문제면 쓰기 전에 반려한다 (12/23)."""
    if not returnable(db, d):
        raise BusinessError(
            "이 입고는 반려할 수 없어요.",
            "이미 차이를 처리(종료·추가 요청)했거나, 자재를 쓰거나 옮긴 뒤예요.",
        )
    reason = (reason or "").strip() or None
    if not reason:
        raise BusinessError("반려 사유를 넣어 주세요.")
    lots = list(db.scalars(select(StockLot).where(StockLot.delivery_id == d.id)))
    received = d.received_qty or ZERO
    if any(not _lot_unused(db, lot, received) for lot in lots):
        raise BusinessError(
            "이미 쓰거나 옮긴 자재라 반려할 수 없어요.",
            "종료나 추가 요청으로 처리해 주세요.",
        )
    for lot in lots:
        db.delete(lot)
    d.status, d.diff_action, d.diff_note = "returned", "returned", reason
    new = _request(db, line, d, d.qty, want)
    unit = line.unit_code
    mat._history(
        line,
        actor,
        "return",
        f"{d.seq}차 {received:,.0f}{unit} 입고 반려 → {new.seq}차 {d.qty:,.0f}{unit} 다시 요청",
        reason,
    )
    audit.record(
        db,
        "receipt_return",
        "purchase_order",
        po.id,
        summary=f"{po.code} {mat.coded(line)} {d.seq}차 반려: {reason}",
    )
    _tell_supplier(
        db,
        po,
        "po.return",
        f"입고 반려 {po.code}",
        f"{mat.named(line)} {received:,.0f}{unit} 반려: {reason}. "
        f"{d.qty:,.0f}{unit}을 다시 납품할 날짜를 확약해 주세요.",
    )
    _after(db, po, line)
    return new


def confirm_requested(
    db: Session,
    po: PurchaseOrder,
    line: PurchaseOrderLine,
    d: Delivery,
    on: date | None,
    actor: mat.Actor,
) -> None:
    """공급사가 추가·재납품 요청에 납품 날짜를 확약한다 (포털, 전화면 대리 입력)."""
    mat._check_scope(po, actor)
    if d not in line.deliveries or d.status != "requested":
        raise BusinessError("확약할 요청이 아니에요.")
    if on is None:
        raise BusinessError("납품할 날짜를 넣어 주세요.")
    d.status, d.confirmed_date, d.first_confirmed_date = "confirmed", on, on
    mat._history(
        line,
        actor,
        "confirm_more",
        f"{d.seq}차 {d.qty:,.0f}{line.unit_code} {on:%m/%d} 확약",
    )
    mat._notify_buyer(
        db,
        po,
        "po.more_confirmed",
        f"추가 납품 확약 {po.code}",
        f"{mat.named(line)} {d.seq}차 {d.qty:,.0f}{line.unit_code} {on:%m/%d}",
    )
    _after(db, po, line)


def status_label(d: Delivery) -> str:
    return rules.DELIVERY_STATUS.get(d.status, d.status)
