"""작업지시의 공정 단가 (12/31, 가이드 1장). 외주 발주·외주 정산·사내 원가가 함께 쓴다.

- 외주: 외주처 단가 → 사내 단가 → 단가 입력 필요
- 사내 원가: 사내 단가 → 확정 견적에서 담당자가 넣은 단가 → 0원
- 단가표 안에서는 세부 공정 → 맞는 조건 수 → 최근 적용 시작일 (md.find_rate)
- 찾은 단가(Terms)는 외주 발주와 실적에 그대로 남긴다. 단가표를 바꿔도 지난 금액이 그대로다
"""

from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import date
from decimal import Decimal
from typing import Any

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


@dataclass(frozen=True)
class Terms:
    """적용한 단가 (12/31, 4단계): 단가표 한 줄 또는 견적 단가. 수량만 바꿔 다시 계산할 수 있다."""

    source: str  # Priced.source
    rate: pp.Rate | None = None
    unit: str | None = None  # 과금 단위 코드
    material_price: Decimal = ZERO  # 공정 원료비 (사내)
    material_basis: str | None = None
    rate_id: int | None = None  # 단가표 줄 (참고)

    @property
    def fixed(self) -> bool:
        """정해진 단가인가. 아니면(단가 입력 필요) 남기지 않고 나중에 다시 찾는다."""
        return self.rate is not None and self.source != "none"


def _plain(v: Any) -> Any:
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, tuple):
        return [{f.name: _plain(getattr(t, f.name)) for f in fields(t)} for t in v]
    if isinstance(v, dict):
        return {str(k): _plain(x) for k, x in v.items()}
    if isinstance(v, pp.Rate):  # 양면합지 2차 단가도 같은 모양
        return {f.name: _plain(getattr(v, f.name)) for f in fields(pp.Rate)}
    return v


def dump(t: Terms) -> dict[str, Any] | None:
    """발주·실적에 남길 모양 (JSONB). 정해진 단가가 없으면 None."""
    if not t.fixed:
        return None
    return {f.name: _plain(getattr(t, f.name)) for f in fields(t)}


def _dec(v: Any) -> Decimal | None:
    return None if v is None else Decimal(v)


def _rate(data: dict[str, Any]) -> pp.Rate:
    r = dict(data)
    for k in ("unit_price", "base_fee", "min_charge", "min_unit", "setup_fee", "spot_fee",
              "special_fee", "fixed_price", "second_rate", "second_setup"):  # fmt: skip
        if k in r:  # 전에 남긴 단가에는 2차 칸이 없다
            r[k] = _dec(r[k])
    r["tiers"] = tuple(
        pp.Tier(Decimal(t["start"]), Decimal(t["unit_price"]), _dec(t["min_unit"]))
        for t in r["tiers"]
    )
    r["spot_only_min"] = {int(k): Decimal(v) for k, v in r["spot_only_min"].items()}
    if r.get("second"):
        r["second"] = _rate(r["second"])
    return pp.Rate(**r)


def load(data: dict[str, Any] | None) -> Terms | None:
    if not data:
        return None
    return Terms(
        source=data["source"],
        rate=_rate(data["rate"]),
        unit=data["unit"],
        material_price=Decimal(data["material_price"]),
        material_basis=data["material_basis"],
        rate_id=data["rate_id"],
    )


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


def _terms(rate: ProcessRate, source: str, fixed: Decimal | None = None) -> Terms:
    return Terms(
        source,
        _calc(rate, fixed),
        rate.unit_code,
        rate.material_price or ZERO,
        rate.material_basis,
        rate.id,
    )


def outsource_terms(db: Session, wo: WorkOrder, on: date | None = None) -> Terms:
    """외주 단가: 외주처 줄만 먼저 찾고, 없을 때 사내 줄. 단가가 0원인 줄은 단가 입력 필요."""
    if wo.partner_id is not None:
        rate = find(db, wo, wo.partner_id, on)
        if rate is not None and not _open(rate):
            return _terms(rate, "partner")
    rate = find(db, wo, None, on)
    if rate is None:
        return Terms("none")
    return _terms(rate, "none" if _open(rate) else "general")


def inhouse_terms(db: Session, wo: WorkOrder) -> Terms:
    """사내 단가: 사내 단가표 → 확정 견적의 단가 → 없음. 출력비(OP00)는 단가표만."""
    rate = find(db, wo, None)
    if rate is not None and (wo.process_code == PLATE or not _open(rate)):
        return _terms(rate, "general")
    price = quote_price(db, wo)
    if rate is not None:
        return _terms(rate, "none" if price is None else "quote", price)
    if price is None:
        return Terms("none")
    unit = wo.process.unit_code
    return Terms("quote", pp.Rate(_basis(unit), price), unit)


def priced(db: Session, wo: WorkOrder, qty: Decimal, t: Terms) -> Priced:
    """단가(지금 찾았거나 발주·실적에 남긴 것) × 수량 → 금액."""
    if t.rate is None:
        return Priced(ZERO, ZERO, qty, None, t.source)
    c = pp.charge(t.rate, work(db, wo, qty, context(db, _job(db, wo))))
    return Priced(pp.won(c.amount), c.unit_price, c.qty, t.unit, t.source, c.at_min)


def outsource(db: Session, wo: WorkOrder, qty: Decimal, on: date | None = None) -> Priced:
    """외주 금액 (지금 단가표)."""
    return priced(db, wo, qty, outsource_terms(db, wo, on))


def inhouse(db: Session, wo: WorkOrder, qty: Decimal) -> Priced:
    """사내 가공비 (지금 단가표)."""
    return priced(db, wo, qty, inhouse_terms(db, wo))


def material_amount(db: Session, wo: WorkOrder, qty: Decimal, t: Terms) -> Decimal:
    """공정 원료비 = 원료비 단가 × 기준 수량 (v1.4 3.4). 사내 단가표의 같은 줄."""
    if not t.material_price or not t.material_basis:
        return ZERO
    w = work(db, wo, qty, context(db, _job(db, wo)))
    return pp.won(t.material_price * pp.basis_qty(t.material_basis, w))  # type: ignore[arg-type]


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
