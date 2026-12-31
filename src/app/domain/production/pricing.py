"""작업지시의 공정 단가 (12/31, 가이드 1장). 외주 발주·외주 정산·사내 원가가 함께 쓴다.

- 외주: 외주처 단가 → 사내 단가 → 단가 입력 필요
- 사내 원가: 사내 단가 → 확정 견적에서 담당자가 넣은 단가 → 0원
- 단가표 안에서는 세부 공정 → 맞는 조건 수 → 최근 적용 시작일 (md.find_rate)
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.calc import ceil_int
from app.calc import process_price as pp
from app.core.errors import BusinessError
from app.domain.masterdata import service as md
from app.domain.masterdata.models import ProcessRate
from app.domain.mes.models import PieceLot
from app.domain.production.models import Job, WorkOrder
from app.domain.sales import service as sales
from app.domain.sales.models import QuoteOption, QuoteOptionBox, SalesOrder, SalesOrderLine

ZERO = Decimal(0)
PLATE, PRINT = "OP00", "OP01"


@dataclass(frozen=True)
class Priced:
    """작업지시 하나의 금액. source: partner 외주처 / general 사내 / quote 견적 / none 없음."""

    amount: Decimal  # 원 단위
    unit_price: Decimal
    qty: Decimal  # 과금 수량
    unit: str | None
    source: str
    at_min: bool = False


def _job(db: Session, wo: WorkOrder) -> Job:
    return db.get_one(Job, wo.job_id)


def context(db: Session, job: Job) -> md.RateContext:
    """단가 조건: 판의 칼사이즈·재질·골·조수·인쇄. 판형은 출력 작업지시(배정한 인쇄기) 먼저."""
    lay = job.layout
    press = next(
        (
            w.detail.code.lower()
            for w in job.work_orders
            if w.process_code == PLATE and w.detail is not None and w.status != "cancelled"
        ),
        None,
    )
    return md.rate_context(db, lay, press=press, up=sum(ll.up for ll in lay.lines))


def work(db: Session, wo: WorkOrder, qty: Decimal, ctx: md.RateContext) -> pp.Work:
    """작업지시 수량(시트·판·EA) → 매수·개수·판 수. 분할 뒤 EA는 그 품목의 조로 매수를 센다."""
    lay = _job(db, wo).layout
    n = int(qty)
    sheets, ea, plates = n, n, 0
    if wo.unit_code == "SHT":
        ea = n * sum(ll.up for ll in lay.lines)
    elif wo.unit_code == "PLATE":
        plates = n
    elif wo.piece_lot_id is not None:
        sheets = ceil_int(Decimal(n) / max(db.get_one(PieceLot, wo.piece_lot_id).up, 1))
    return pp.Work(
        sheets=sheets,
        qty=ea,
        area=sales.sheet_area_m2(lay.size),
        plates=plates,
        colors=sales.colors_of(lay),
        press=ctx.press,
        faces=(
            pp.Face(lay.front_colors or 0, lay.front_spot or 0),
            pp.Face(lay.back_colors or 0, lay.back_spot or 0),
        ),
    )


def _basis(unit: str) -> pp.Basis:
    if unit not in pp.UNIT_BASIS:
        raise BusinessError(f"공정 단가에 쓸 수 없는 과금 단위예요: {unit}")
    return pp.UNIT_BASIS[unit]


def _calc(rate: ProcessRate, price: Decimal | None = None) -> pp.Rate:
    return pp.Rate(
        basis=_basis(rate.unit_code),
        unit_price=rate.unit_price,
        base_fee=rate.base_fee,
        min_charge=rate.min_charge,
        min_unit=rate.min_unit,
        setup_fee=rate.setup_fee,
        spot_fee=rate.spot_fee,
        special_fee=rate.special_fee,
        tiers=tuple(pp.Tier(t.start, t.unit_price, t.min_unit) for t in rate.tiers),
        tier_basis=rate.tier_basis,  # type: ignore[arg-type]
        tier_linear=rate.tier_linear,
        equiv_colors=rate.equiv_colors,
        fixed_price=price,
        per_face=rate.process_code == PRINT
        and (rate.unit_code in ("SHTE", "REAMC") or bool(rate.spot_fee)),
        spot_only_min=pp.parse_spot_only(rate.spot_only_min),
    )


def _open(rate: ProcessRate) -> bool:
    """단가를 사람이 넣어야 하는 줄: 단가가 0원이고, 견적마다 넣는 공정이거나 다른 금액도 없음.
    기본비·최소 금액만 있는 줄은 정액으로 본다."""
    flat = rate.base_fee or rate.min_charge or rate.setup_fee
    return not rate.unit_price and not rate.tiers and (rate.needs_price or not flat)


def find(
    db: Session, wo: WorkOrder, partner_id: int | None, on: date | None = None
) -> ProcessRate | None:
    """그 업체(비우면 사내) 단가표에서 이 작업에 가장 잘 맞는 줄."""
    ctx = context(db, _job(db, wo))
    return md.find_rate(db, wo.process_code, wo.process_detail_id, partner_id, ctx, on)


def _price(
    db: Session, wo: WorkOrder, rate: ProcessRate, qty: Decimal, source: str, fixed: Decimal | None
) -> Priced:
    ctx = context(db, _job(db, wo))
    c = pp.charge(_calc(rate, fixed), work(db, wo, qty, ctx))
    return Priced(pp.won(c.amount), c.unit_price, c.qty, rate.unit_code, source, c.at_min)


def outsource(db: Session, wo: WorkOrder, qty: Decimal, on: date | None = None) -> Priced:
    """외주 금액: 외주처 줄만 먼저 찾고, 없을 때 사내 줄. 단가가 0원인 줄은 단가 입력 필요."""
    if wo.partner_id is not None:
        rate = find(db, wo, wo.partner_id, on)
        if rate is not None and not _open(rate):
            return _price(db, wo, rate, qty, "partner", None)
    rate = find(db, wo, None, on)
    if rate is None:
        return Priced(ZERO, ZERO, qty, None, "none")
    return _price(db, wo, rate, qty, "none" if _open(rate) else "general", None)


def inhouse(db: Session, wo: WorkOrder, qty: Decimal) -> Priced:
    """사내 가공비: 사내 단가 → 확정 견적의 단가 → 0원. 출력비(OP00)는 단가표만."""
    rate = find(db, wo, None)
    if rate is not None and (wo.process_code == PLATE or not _open(rate)):
        return _price(db, wo, rate, qty, "general", None)
    price = quote_price(db, wo)
    if rate is not None:
        return _price(db, wo, rate, qty, "none" if price is None else "quote", price)
    if price is None:
        return Priced(ZERO, ZERO, qty, None, "none")
    unit = wo.process.unit_code
    ctx = context(db, _job(db, wo))
    c = pp.charge(pp.Rate(_basis(unit), price), work(db, wo, qty, ctx))
    return Priced(pp.won(c.amount), price, c.qty, unit, "quote")


def material_amount(db: Session, wo: WorkOrder, qty: Decimal) -> Decimal:
    """공정 원료비 = 원료비 단가 × 기준 수량 (v1.4 3.4). 사내 단가표의 같은 줄."""
    rate = find(db, wo, None)
    if rate is None or not rate.material_price or not rate.material_basis:
        return ZERO
    w = work(db, wo, qty, context(db, _job(db, wo)))
    return pp.won(rate.material_price * pp.basis_qty(rate.material_basis, w))  # type: ignore[arg-type]


# ---------------------------------------------------------------- 견적에서 넣은 단가


def _option(db: Session, job: Job, item_id: int | None) -> QuoteOption | None:
    """이 Job의 확정 견적 안: 발주서 줄이 이어진 안, 없으면(재발주) 같은 판·품목의 최근 줄."""
    lines = [ji.order_line for ji in job.items if item_id is None or ji.item_id == item_id]
    lines += [ji.order_line for ji in job.items if ji.order_line not in lines]
    box_id = next((ln.option_box_id for ln in lines if ln.option_box_id), None)
    if box_id is None:
        box_id = db.scalar(
            select(SalesOrderLine.option_box_id)
            .join(SalesOrder, SalesOrder.id == SalesOrderLine.order_id)
            .where(
                SalesOrderLine.option_box_id.is_not(None),
                SalesOrderLine.layout_id == job.layout_id,
                SalesOrderLine.item_id.in_([ln.item_id for ln in lines]),
                SalesOrder.status != "cancelled",
            )
            .order_by(SalesOrderLine.id.desc())
            .limit(1)
        )
    box = db.get(QuoteOptionBox, box_id) if box_id else None
    return db.get(QuoteOption, box.option_id) if box else None


def quote_price(db: Session, wo: WorkOrder) -> Decimal | None:
    """확정 견적에서 담당자가 넣은 이 공정의 단가. 넣지 않았으면 None."""
    piece = db.get(PieceLot, wo.piece_lot_id) if wo.piece_lot_id else None
    item_id = piece.item_id if piece else None
    opt = _option(db, _job(db, wo), item_id)
    if opt is None:
        return None
    usual = md.marked_default_detail_id(db, wo.process_code)
    detail = wo.process_detail_id or usual
    return next(
        (
            p.unit_price
            for p in opt.processes
            if p.process_code == wo.process_code
            and (p.process_detail_id or usual) == detail
            and p.item_id in (None, item_id)
            and p.unit_price is not None
        ),
        None,
    )
