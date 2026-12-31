"""원가·정산·월 마감 (설계서 12장·16.2, 개발 계획 M6).

Job 원가는 실적(WorkResult)과 Lot 사용 이력(LotUsage)에서 그때그때 계산한다.

    Split 전 공동원가 = 자재비(원지·원단·부자재) + 판비(판재 + 출력) + 사내 가공비 + 외주비
    품목 배부액      = 공동원가 × 배부 비율 (기본 점유 면적, 미결 16)
    완제품 개당 원가 = (배부액 + Split 후 가공·외주비 + 투입 구성품 원가) ÷ 완성 양품

- 사내 가공비는 공정단가표 표준 단가 MAX(기본비 + 단가 × 투입, 최소 정산) (미결 19).
- 외주비는 정산 금액 = 받는 쪽 확인 수량 × 단가, 최소 정산 (16.2). 아직 안 받았으면 실적 양품.
- 손실 원가: 다시 출력한 판(두 번째부터의 출력 실적, 디자인 변경 포함)은 따로 모아
  공동원가에 넣는다.
- 불량품 원가는 같은 품목의 양품이 흡수한다 (12.2).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.calc import UNIT_PRICE_PLACES, WON
from app.calc import quote as quote_calc
from app.calc.allocation import allocate
from app.core import audit, clock, setting
from app.core.errors import BusinessError
from app.domain.costing import period
from app.domain.costing.models import (
    CLOSE_STEPS,
    CostSnapshot,
    MonthClose,
    Settlement,
    SettlementLine,
)
from app.domain.masterdata.models import Item, LayoutLine, ProcessRate
from app.domain.masterdata.service import item_tags, marked_default_detail_id
from app.domain.masterdata.sheet_size import SheetSize
from app.domain.material import manual, preorder
from app.domain.material import service as material
from app.domain.material.models import Delivery, PurchaseOrder, PurchaseOrderLine, StockLot
from app.domain.mes import service as mes
from app.domain.mes.models import LotMove, LotUsage, OutsourceOrder, PieceLot, WorkResult
from app.domain.production import die, lots
from app.domain.production import rules as prod_rules
from app.domain.production.models import Job, JobItem, PrepTask, WorkOrder
from app.domain.sales import service as sales
from app.domain.sales.models import DesignRequest, QuoteTier, SalesOrder, SalesOrderLine
from app.domain.shipping.models import Shipment, ShipmentCharge, ShipmentLine, ShipmentPick

ZERO = Decimal(0)
ELEMENTS = {
    "material": "자재비",
    "plate": "판비",
    "process": "사내 가공비",
    "outsource": "외주비",
    "loss": "손실 원가",
    "component": "구성품·부속품",
}


def won(v: Decimal) -> Decimal:
    return v.quantize(WON, rounding=ROUND_HALF_UP)


# ================================================================ 단가


def lot_unit_cost(
    db: Session, lot_id: int | None, item: Item, size: SheetSize | None = None
) -> Decimal:
    """Lot 단가: 입고 = 발주 단가, 확정된 완제품·구성품 = 원가 확정 단가, 없으면 현재 단가.
    size = Lot 없이 쓴 원지·원단의 시트 규격 (재고 부족분)."""
    lot = db.get(StockLot, lot_id) if lot_id is not None else None
    if lot is not None and lot.unit_cost is not None:
        return lot.unit_cost
    sp = material.supplier_price(db, item, size=lot.size if lot is not None else size)
    return sp[1] if sp else ZERO


def _inhouse_rate(db: Session, wo: WorkOrder) -> ProcessRate | None:
    rates = list(
        db.scalars(
            select(ProcessRate)
            .where(
                ProcessRate.process_code == wo.process_code,
                ProcessRate.partner_id.is_(None),
                ProcessRate.is_active.is_(True),
            )
            .order_by(ProcessRate.valid_from.desc().nulls_last(), ProcessRate.id.desc())
        )
    )
    # 세부 공정이 같은 줄 → 세부 공정 없는 줄 → 아무 줄 (다른 세부 공정 단가를 먼저 쓰지 않게)
    # 세부 공정이 빈 작업지시는 기본 세부 공정 (12/18: 접착 → 단면접착)
    detail_id = wo.process_detail_id or marked_default_detail_id(db, wo.process_code)
    return (
        next((r for r in rates if r.process_detail_id == detail_id), None)
        or next((r for r in rates if r.process_detail_id is None), None)
        or (rates[0] if rates else None)
    )


def inhouse_amount(db: Session, wo: WorkOrder, qty: Decimal) -> Decimal:
    """사내 가공비 = 공정단가표(사내 줄) MAX(기본비 + 단가 × 수량, 최소 정산) (미결 19)."""
    rate = _inhouse_rate(db, wo)
    if rate is None:
        return ZERO
    return won(max(rate.base_fee + rate.unit_price * qty, rate.min_charge))


def raw_material_amount(db: Session, job: Job, wo: WorkOrder, qty: Decimal) -> Decimal:
    """공정 원료비 = 실적 수량 × 표준 원료비 (v1.4 3.4).
    출력은 판 단가: 재고에서 뺀 판재 금액이 없을 때만 (12/31, _wo_lines)."""
    rate = _inhouse_rate(db, wo)
    if rate is None or not rate.material_price:
        return ZERO
    basis = rate.material_basis
    if basis not in ("sheet", "sheet_color", "m2", "ea", "plate"):
        return ZERO
    area = sales.sheet_area_m2(job.layout.size)  # 판 구성 시트 규격 (12/20)
    if basis == "m2":  # ㎡는 소수까지
        mq = qty * area
    else:
        n = int(qty)
        colors = max((sales.colors_of(ji.item) for ji in job.items), default=0)
        mq = quote_calc.basis_qty(
            basis,  # type: ignore[arg-type]
            sheets=n,
            qty=n,
            plates=n,
            colors=colors,
            sheet_area=area,
        )
    return won(rate.material_price * mq)


@dataclass
class OsSettle:
    os: OutsourceOrder
    qty: Decimal  # 정산 수량
    unit_price: Decimal
    amount: Decimal
    confirmed: bool  # 받는 쪽이 확인한 수량인가
    received_at: datetime | None
    note: str | None


def os_settle(db: Session, os: OutsourceOrder) -> OsSettle | None:
    """외주 정산 금액 (16.2): 받는 쪽 확인 수량 × 단가, 최소 정산. 실적 전이면 None."""
    wo = mes.os_wo(db, os)
    res = mes.result_of(db, wo)
    if res is None:
        return None
    lot = (
        LotMove.piece_lot_id == wo.piece_lot_id
        if wo.piece_lot_id
        else LotMove.piece_lot_id.is_(None)
    )
    mv = db.scalar(
        select(LotMove)
        .where(
            LotMove.job_id == mes.job_of(db, wo).id,
            lot,
            LotMove.from_partner_id == os.partner_id,
            LotMove.status.in_(("received", "diff")),
        )
        .order_by(LotMove.id.desc())
    )
    qty = mv.received_qty if mv is not None and mv.received_qty is not None else res.good_qty
    op = mes.os_price(db, wo, qty)
    price, amount = op.unit_price, op.amount
    raw = price * op.qty
    note = "최소 정산 적용" if amount > raw else None
    return OsSettle(
        os, qty, price, won(amount), mv is not None, mv.received_at if mv else None, note
    )


# ================================================================ Job 원가 (12.1~12.3)


@dataclass
class CostLine:
    element: str
    label: str
    amount: Decimal
    wo: WorkOrder | None = None
    same_job_item: int | None = None  # 같은 Job에서 나온 구성품이면 그 품목


@dataclass
class ItemCost:
    ji: JobItem
    piece: PieceLot | None
    weight: Decimal
    ratio: Decimal = ZERO  # 배부 비율
    allocated: Decimal = ZERO  # 공동원가 배부액
    split_qty: Decimal = ZERO  # Split 양품 (배부액을 나누는 수량)
    lines: list[CostLine] = field(default_factory=list)  # Split 후 가공·외주·구성품
    final_qty: Decimal = ZERO  # 완성 양품
    by_element: dict[str, Decimal] = field(default_factory=dict)  # 배부 포함 요소별
    # 비교 (12/14): 단 면적 × 조 기준으로 배부했다면. 비교할 수 없으면 None
    compare_ratio: Decimal | None = None
    compare_allocated: Decimal | None = None

    @property
    def compare_unit_cost(self) -> Decimal | None:
        if self.compare_allocated is None or not self.final_qty:
            return None
        total = self.compare_allocated + (self.total - self.allocated)
        return (total / self.final_qty).quantize(UNIT_PRICE_PLACES)

    @property
    def compare_diff(self) -> Decimal | None:
        """비교 개당 원가가 실제보다 몇 % 높고 낮은지 (실제 대비)."""
        c, u = self.compare_unit_cost, self.unit_cost
        if c is None or not u:
            return None
        return ((c - u) / u).quantize(Decimal("0.001"))

    @property
    def split_unit(self) -> Decimal:
        return (
            (self.allocated / self.split_qty).quantize(UNIT_PRICE_PLACES)
            if self.split_qty
            else ZERO
        )

    @property
    def total(self) -> Decimal:
        return self.allocated + sum((c.amount for c in self.lines), ZERO)

    @property
    def unit_cost(self) -> Decimal:
        return (self.total / self.final_qty).quantize(UNIT_PRICE_PLACES) if self.final_qty else ZERO


@dataclass
class JobCost:
    job: Job
    basis: str
    common: list[CostLine]
    items: list[ItemCost]
    done: bool  # 모든 개체 Lot이 끝났나 (원가 확정 가능)
    # 분할 납품 (12/18): Lot(하위 Job)은 모 Job 인쇄 원가를 시트 비율로 받고,
    # 모 Job은 Lot들의 원가를 모아 최종 원가를 본다
    parent_share: Decimal = ZERO  # Lot: common 중 모 Job에서 받은 인쇄 배부액
    sheets: int = 0  # Lot: 가져간 시트 (실제 투입, 시작 전이면 계획)
    lots: list[JobCost] = field(default_factory=list)  # 모 Job: Lot별 원가

    @property
    def cancelled(self) -> bool:
        """발주서 취소로 Split 전에 멈춘 Job: 들어간 원가는 전부 손실 (12.1)."""
        return self.job.status == "cancelled"

    @property
    def common_total(self) -> Decimal:
        return sum((c.amount for c in self.common), ZERO)

    def element_total(self, element: str) -> Decimal:
        return sum((c.amount for c in self.common if c.element == element), ZERO)

    @property
    def total(self) -> Decimal:
        """이 Job에 잡힌 원가 전체 (공동원가 + Split 뒤)."""
        return self.common_total + sum((c.amount for i in self.items for c in i.lines), ZERO)

    @property
    def own_total(self) -> Decimal:
        """모 Job에서 받은 인쇄 배부를 뺀, 이 Job 자신의 원가 (Lot이면 후공정 원가)."""
        return self.total - self.parent_share

    @property
    def lot_sheets(self) -> int:
        return sum(c.sheets for c in self.lots if c.job.status != "cancelled")

    @property
    def unassigned_share(self) -> Decimal:
        """모 Job 인쇄 원가 중 아직 Lot에 넘기지 않은 몫."""
        assigned = sum((c.parent_share for c in self.lots if c.job.status != "cancelled"), ZERO)
        return self.common_total - assigned

    @property
    def grand_total(self) -> Decimal:
        """모 Job 최종 원가 = 자신(인쇄·자재) + Lot들의 후공정 원가."""
        live = [c for c in self.lots if c.job.status != "cancelled"]
        return self.common_total + sum((c.own_total for c in live), ZERO)

    @property
    def lot_final_qty(self) -> Decimal:
        return sum(
            (i.final_qty for c in self.lots if c.job.status != "cancelled" for i in c.items),
            ZERO,
        )


def _results(db: Session, wo: WorkOrder) -> list[WorkResult]:
    return list(
        db.scalars(
            select(WorkResult).where(WorkResult.work_order_id == wo.id).order_by(WorkResult.id)
        )
    )


def _wo_lines(
    db: Session, wo: WorkOrder, piece_units: dict[int, Decimal], *, post: bool
) -> list[CostLine]:
    """작업지시 하나의 원가 줄: 자재·구성품 사용 + 사내 가공비 또는 외주비.

    처음 출력 뒤에 다시 출력한 판 = 손실 (일부만 다시 출력해도 그 판 수만큼, 12/31).
    """
    out: list[CostLine] = []
    results = _results(db, wo)
    name = wo.process.name + (f"·{wo.detail.name}" if wo.detail else "")
    for i, res in enumerate(results):
        lost = wo.process_code == "OP00" and i > 0  # 다시 출력한 판 (12/31)
        plate_used = False  # 재고에서 뺀 판재 금액이 있음
        for u in db.scalars(
            select(LotUsage).where(LotUsage.result_id == res.id, LotUsage.kind == "consume")
        ):
            if u.piece_lot_id is not None:
                continue  # 개체 Lot 자신의 흐름 기록 (원가 아님)
            same_unit = piece_units.get(u.stock_lot_id) if u.stock_lot_id else None
            same_job = same_unit is not None
            # 같은 Job(같은 판)에서 나온 구성품은 그 품목 배부 단가
            unit = (
                same_unit
                if same_job
                else lot_unit_cost(
                    db, u.stock_lot_id, u.item, mes.job_of(db, wo).layout.size_of(u.item_id)
                )
            )
            amount = won(u.qty * unit)
            if not amount:
                continue  # 단가가 없는 자재 (잉크·접착제 등, 자재 단가에 넣으면 잡힌다)
            plate_used = plate_used or wo.process_code == "OP00"
            if post:
                el = "component"
            elif wo.process_code == "OP00":
                el = "plate"
            else:
                el = "material"
            out.append(
                CostLine(
                    "loss" if lost else el,
                    f"{name}: {u.item.name} {u.qty:,.0f}{u.item.base_unit}",
                    amount,
                    wo,
                    u.item_id if same_job else None,
                )
            )
        if wo.is_outsourced:
            os = mes.os_of(db, wo)
            st = os_settle(db, os) if os else None
            amount = st.amount if st else ZERO
            label = f"{name} 외주 {wo.partner.name if wo.partner else ''}".strip()
            if st:
                label += f" ({st.qty:,.0f} × {st.unit_price:,.1f}"
                label += f", {st.note})" if st.note else ")"
            out.append(CostLine("loss" if lost else "outsource", label, amount, wo))
        else:
            amount = inhouse_amount(db, wo, res.input_qty)
            el = "plate" if wo.process_code == "OP00" else "process"
            out.append(
                CostLine(
                    "loss" if lost else el,
                    f"{name} 가공 {res.input_qty:,.0f}{wo.unit_code}",
                    amount,
                    wo,
                )
            )
            raw = raw_material_amount(db, mes.job_of(db, wo), wo, res.input_qty)
            if raw and not plate_used:
                out.append(
                    CostLine(
                        "loss" if lost else el,
                        f"{name} {'판 단가' if wo.process_code == 'OP00' else '원료'}",
                        raw,
                        wo,
                    )
                )
    return out


def _weights(db: Session, job: Job, basis: str, pieces: dict[int, PieceLot]) -> list[Decimal]:
    """배부 가중치 (변경 검토 2.6). sheet = 판 구성의 조 수 비율(같은 판 부속품 0),
    area = 단 면적 × 조 비교 비율. 판 구성에 없으면 Job의 조."""
    lines = {ln.item_id: ln for ln in db.scalars(
        select(LayoutLine).where(LayoutLine.layout_id == job.layout_id)
    )}  # fmt: skip
    out = []
    for ji in job.items:
        p = pieces.get(ji.item_id)
        ln = lines.get(ji.item_id)
        if basis == "quantity":
            out.append(p.good_qty if p else ji.expected_qty)
        elif ln is None:
            out.append(Decimal(ji.up))
        elif basis == "area" and ln.compare_ratio is not None:
            out.append(ln.compare_ratio)
        else:
            out.append(ln.allocation_ratio if ln.allocation_ratio is not None else Decimal(ji.up))
    if not sum(out, ZERO):  # 부속품만 있는 Job (별도 생산 등)
        return [Decimal(ji.up) for ji in job.items]
    return out


def _compare_weights(db: Session, job: Job) -> list[Decimal] | None:
    """단 면적 비교 가중치. 같은 품목만 앉힌 판·고가 없는 품목이 있으면 None."""
    lines = {ln.item_id: ln for ln in db.scalars(
        select(LayoutLine).where(LayoutLine.layout_id == job.layout_id)
    )}  # fmt: skip
    out = []
    for ji in job.items:
        ln = lines.get(ji.item_id)
        if ln is None or ln.compare_ratio is None:
            return None
        out.append(ln.compare_ratio)
    return out if sum(out, ZERO) > 0 else None


def job_cost(db: Session, job: Job) -> JobCost:
    basis = str(setting.get(db, setting.ALLOCATION_BASIS))
    pieces = {p.item_id: p for p in db.scalars(select(PieceLot).where(PieceLot.job_id == job.id))}
    common: list[CostLine] = []
    for wo in job.work_orders:
        if wo.piece_lot_id is None:
            common += _wo_lines(db, wo, {}, post=False)
    parent_lines = _parent_share(db, job)
    common = parent_lines + common
    weights = _weights(db, job, basis, pieces)
    total = sum((c.amount for c in common), ZERO)
    shares = allocate(total, weights) if sum(weights, ZERO) > 0 else [ZERO] * len(weights)
    wsum = sum(weights, ZERO) or Decimal(1)
    cmp_w = _compare_weights(db, job) if basis == "sheet" else None
    cmp_sum = sum(cmp_w, ZERO) if cmp_w else ZERO
    cmp_shares = allocate(total, cmp_w) if cmp_w else None
    items: list[ItemCost] = []
    for ji, w, share in zip(job.items, weights, shares, strict=True):
        p = pieces.get(ji.item_id)
        ic = ItemCost(ji, p, w, (w / wsum).quantize(Decimal("0.0001")), share)
        if cmp_shares is not None and cmp_w is not None:
            ic.compare_ratio = (cmp_w[len(items)] / cmp_sum).quantize(Decimal("0.0001"))
            ic.compare_allocated = cmp_shares[len(items)]
        ic.split_qty = p.good_qty if p else ZERO
        ic.final_qty = p.qty if p else ZERO
        for el in ELEMENTS:  # 배부액을 요소별로도 나눠 둔다 (견적 대비 실제)
            ic.by_element[el] = won(
                sum((c.amount for c in common if c.element == el), ZERO) * w / wsum
            )
        items.append(ic)
    # 같은 Job에서 나온 구성품 Lot(속지)의 단가 = 그 품목 배부액 ÷ Split 양품
    piece_units: dict[int, Decimal] = {}
    for ic in items:
        if ic.piece is None:
            continue
        lot_id = db.scalar(select(StockLot.id).where(StockLot.lot_no == ic.piece.code))
        if lot_id is not None and ic.split_qty:
            piece_units[lot_id] = ic.split_unit
    for ic in items:
        if ic.piece is None:
            continue
        for wo in job.work_orders:
            if wo.piece_lot_id == ic.piece.id:
                ic.lines += _wo_lines(db, wo, piece_units, post=True)
        for c in ic.lines:
            ic.by_element[c.element] = ic.by_element.get(c.element, ZERO) + c.amount
    done = bool(pieces) and all(p.status in ("stocked", "done") for p in pieces.values())
    out = JobCost(job, basis, common, items, done)
    out.parent_share = sum((c.amount for c in parent_lines), ZERO)
    if job.parent_job_id is not None:
        out.sheets = lots.lot_sheets(db, job)
    if job.parent_job_id is None:
        out.lots = [
            job_cost(db, lot)
            for lot in db.scalars(
                select(Job).where(Job.parent_job_id == job.id).order_by(Job.lot_no)
            ).unique()
        ]
    return out


def _parent_share(db: Session, job: Job) -> list[CostLine]:
    """분할 납품 Lot (12/18): 모 Job 인쇄 원가(판·자재·인쇄·손실)를 시트 비율로 받는다.

    비율 = Lot이 가져간 시트(실제 투입, 시작 전이면 계획) ÷ 인쇄 양품(인쇄 전이면 계획 투입).
    인쇄 불량은 양품으로 나누니 Lot들이 함께 진다. 모 Job이 남은 시트를 두고 종료되면
    Lot 시트 합계로 나눠 남은 시트 손실도 Lot들이 진다.
    모 Job 자신의 작업지시만 본다 (모 Job 원가를 다시 부르지 않는다)."""
    if job.parent_job_id is None:
        return []
    parent = db.get(Job, job.parent_job_id)
    if parent is None:
        return []
    mine = lots.lot_sheets(db, job)
    assigned = lots.assigned_sheets(db, parent)
    avail = lots.available_sheets(db, parent)
    base = assigned if parent.status == "closed" else max(avail, assigned)
    if not base or not mine:
        return []
    own: dict[str, Decimal] = {}
    for wo in parent.work_orders:
        if wo.piece_lot_id is None:
            for c in _wo_lines(db, wo, {}, post=False):
                own[c.element] = own.get(c.element, ZERO) + c.amount
    ratio = Decimal(mine) / Decimal(base)
    label = f"모 Job {parent.code} 인쇄 배부 ({mine:,}/{base:,}매)"
    return [
        CostLine(el, f"{label}: {ELEMENTS[el]}", won(amount * ratio))
        for el, amount in own.items()
        if won(amount * ratio)
    ]


# ================================================================ 견적 대비 실제 (12.5)


@dataclass
class Compare:
    line: SalesOrderLine
    tier: QuoteTier | None
    item: ItemCost | None
    quote: dict[str, Decimal]  # 발주서 수량으로 환산한 견적 원가
    actual: dict[str, Decimal]  # 완성 양품 기준이 아니라 발주서 수량 기준 (개당 원가 × 발주서 수량)


COMPARE_KEYS = {
    "material": "자재비",
    "plate": "판비",
    "process": "가공비 (사내+외주)",
    "component": "구성품비",
}


def compare_line(db: Session, line: SalesOrderLine, cost: JobCost | None) -> Compare:
    tier = db.get(QuoteTier, line.quote_tier_id) if line.quote_tier_id else None
    ic = next((i for i in cost.items if i.ji.order_line_id == line.id), None) if cost else None
    quote: dict[str, Decimal] = {}
    if tier is not None and tier.qty:
        f = line.qty / tier.qty
        quote = {
            "material": won(tier.material_cost * f),
            "plate": won(tier.plate_cost * f),
            "process": won(tier.process_cost * f),
            "component": won(tier.component_cost * f),
        }
        quote["total"] = sum(quote.values(), ZERO)
    actual: dict[str, Decimal] = {}
    if ic is not None and ic.final_qty and cost is not None:
        f = line.qty / ic.final_qty
        e = dict(ic.by_element)
        # 같은 판에서 나온 구성품(속지)은 견적에서도 판 원가에 들어 있다 → 요소별로 되돌린다
        for c in ic.lines:
            src = next((i for i in cost.items if i.ji.item_id == c.same_job_item), None)
            if c.same_job_item is None or src is None or not src.allocated:
                continue
            e["component"] = e.get("component", ZERO) - c.amount
            for el, v in src.by_element.items():
                if el != "component":
                    e[el] = e.get(el, ZERO) + v * c.amount / src.allocated
        actual = {
            "material": won(e.get("material", ZERO) * f),
            "plate": won((e.get("plate", ZERO) + e.get("loss", ZERO)) * f),
            "process": won((e.get("process", ZERO) + e.get("outsource", ZERO)) * f),
            "component": won(e.get("component", ZERO) * f),
        }
        actual["total"] = sum(actual.values(), ZERO)
    return Compare(line, tier, ic, quote, actual)


# ================================================================ 정산 (16.2, 17.6)


def _span(month: str) -> tuple[date, date]:
    y, m = (int(x) for x in month.split("-"))
    start = date(y, m, 1)
    end = date(y + (m == 12), m % 12 + 1, 1)
    return start, end


def _settlement(db: Session, month: str, partner_id: int, kind: str) -> Settlement:
    s = db.scalar(
        select(Settlement).where(
            Settlement.month == month, Settlement.partner_id == partner_id, Settlement.kind == kind
        )
    )
    if s is None:
        s = Settlement(month=month, partner_id=partner_id, kind=kind, status="draft")
        db.add(s)
        db.flush()
    return s


def build_settlements(
    db: Session, month: str, kinds: tuple[str, ...] | None = None
) -> list[Settlement]:
    """그 달 정산서를 (다시) 만든다. 확정된 정산서는 그대로 둔다.
    kinds = 만들 종류 (정산 권한이 있는 종류만, 12/18). 없으면 전부."""
    start, end = _span(month)
    rows: dict[tuple[int, str], list[SettlementLine]] = defaultdict(list)
    for d, ln, po in db.execute(
        select(Delivery, PurchaseOrderLine, PurchaseOrder)
        .join(PurchaseOrderLine, Delivery.line_id == PurchaseOrderLine.id)
        .join(PurchaseOrder, PurchaseOrderLine.po_id == PurchaseOrder.id)
        .where(
            Delivery.status == "received",
            Delivery.received_on >= start,
            Delivery.received_on < end,
        )
        .order_by(Delivery.received_on, Delivery.id)
    ).all():
        qty = d.received_qty or ZERO
        # 발주한 쪽 정산: 부자재 = 관리, 원지·원단·구매품·구매 부속품 = 영업 (12/24)
        kind = "sub" if manual.group_of(ln.item) == "sub" else "sheet"
        rows[(po.partner_id, kind)].append(
            SettlementLine(
                delivery_id=d.id,
                ref=po.code,
                description=f"{material.named(ln)} 입고 {d.received_on:%m/%d}",
                qty=qty,
                unit_code=ln.unit_code,
                unit_price=ln.unit_price,
                amount=won(qty * ln.unit_price),
            )
        )
    lo = datetime.combine(start, time.min, tzinfo=clock.now().tzinfo)
    hi = datetime.combine(end, time.min, tzinfo=clock.now().tzinfo)
    for os in db.scalars(select(OutsourceOrder).where(OutsourceOrder.status == "done")):
        st = os_settle(db, os)
        if st is None or not st.confirmed or st.received_at is None:
            continue  # 받는 쪽 확인 전이면 다음 달로
        if not (lo <= st.received_at < hi):
            continue
        wo = mes.os_wo(db, os)
        rows[(os.partner_id, "outsource")].append(
            SettlementLine(
                outsource_order_id=os.id,
                ref=os.code,
                description=f"{wo.process.name} {wo.code}",
                qty=st.qty,
                unit_code=os.unit_code,
                unit_price=st.unit_price,
                amount=st.amount,
                note=st.note,
            )
        )
    if kinds is not None:
        rows = defaultdict(list, {k: v for k, v in rows.items() if k[1] in kinds})
    out = []
    for (partner_id, kind), lines in rows.items():
        s = _settlement(db, month, partner_id, kind)
        if s.status == "confirmed":
            out.append(s)
            continue
        s.lines.clear()
        db.flush()
        s.lines.extend(lines)
        s.amount = sum((x.amount for x in lines), ZERO)
        out.append(s)
    # 근거가 없어진 작성 정산서는 지운다
    for s in db.scalars(
        select(Settlement).where(Settlement.month == month, Settlement.status == "draft")
    ):
        if (s.partner_id, s.kind) not in rows and (kinds is None or s.kind in kinds):
            db.delete(s)
    db.flush()
    return sorted(out, key=lambda s: (s.kind, s.partner.code))


def settlements(db: Session, month: str) -> list[Settlement]:
    return list(
        db.scalars(select(Settlement).where(Settlement.month == month).order_by(Settlement.kind))
    )


def confirm_settlement(db: Session, s: Settlement) -> None:
    if s.status != "draft":
        raise BusinessError("작성 상태 정산서만 확정할 수 있어요.")
    s.status, s.confirmed_at = "confirmed", clock.now()
    audit.record(
        db, "confirm", "settlement", s.id, summary=f"{s.month} {s.partner.name} {s.amount:,.0f}"
    )


# ================================================ 월 마감 (매출 → 정산 → 실사 → 원가 → 잠금)


STEP_LABEL = {
    "sales": "매출 확정",
    "settle": "정산 확정",
    "count": "재고 실사",
    "cost": "원가 확정",
    "lock": "잠금",
}


def month_close(db: Session, month: str) -> MonthClose:
    mc = db.scalar(select(MonthClose).where(MonthClose.month == month))
    if mc is None:
        mc = MonthClose(month=month)
        db.add(mc)
        db.flush()
    return mc


def revenue(db: Session, month: str) -> Decimal:
    """그달 매출 = 출하 확정 + 준비 비용 청구(고객 청구로 정한 목형비, 12.4)."""
    start, end = _span(month)
    shipped = db.scalar(
        select(func.sum(ShipmentLine.amount))
        .join(Shipment, ShipmentLine.shipment_id == Shipment.id)
        .where(
            Shipment.status == "confirmed",
            Shipment.ship_date >= start,
            Shipment.ship_date < end,
        )
    )
    extra = db.scalar(  # 거래명세표의 품목 없는 줄 (개발비·고객 청구, 변경 검토 3.8)
        select(func.sum(ShipmentCharge.amount))
        .join(Shipment, ShipmentCharge.shipment_id == Shipment.id)
        .where(
            Shipment.status == "confirmed",
            Shipment.ship_date >= start,
            Shipment.ship_date < end,
        )
    )
    return (
        (shipped or ZERO)
        + (extra or ZERO)
        + sum((r.amount for r in billed_charges(db, month)), ZERO)
    )


def close_blockers(db: Session, mc: MonthClose, step: str) -> list[str]:
    """그 단계를 끝낼 수 없는 이유. 앞 단계가 안 끝났으면 그것부터."""
    i = CLOSE_STEPS.index(step)
    for prev in CLOSE_STEPS[:i]:
        if not mc.done(prev):
            return [f"앞 단계 '{STEP_LABEL[prev]}'부터 끝내 주세요."]
    start, end = _span(mc.month)
    out = []
    if step == "sales":
        n = db.scalar(
            select(func.count(Shipment.id)).where(
                Shipment.status == "draft", Shipment.ship_date >= start, Shipment.ship_date < end
            )
        )
        if n:
            out.append(f"확정하지 않은 출하 지시가 {n}건 있어요.")
    elif step == "settle":
        draft = [s for s in settlements(db, mc.month) if s.status == "draft"]
        if draft:
            out.append(f"확정하지 않은 정산서가 {len(draft)}건 있어요.")
    return out


def finish_step(
    db: Session, mc: MonthClose, step: str, user_id: int | None, note: str | None = None
) -> None:
    if mc.done(step):
        raise BusinessError("이미 끝낸 단계예요.")
    blockers = close_blockers(db, mc, step)
    if blockers:
        raise BusinessError(blockers[0])
    if step == "sales":
        mc.revenue = revenue(db, mc.month)
    elif step == "count":
        mc.count_note = note or "부자재 월 실사 확인"
    elif step == "cost":
        fix_costs(db, mc.month)
        mc.loss = loss_total(db, mc.month)  # 그달 손실 원가 (목형비·선발주·취소 Job)
    setattr(mc, f"{step}_at", clock.now())
    mc.closed_by = user_id
    audit.record(
        db, f"close_{step}", "month_close", mc.id, summary=f"{mc.month} {STEP_LABEL[step]}"
    )


def unlock(db: Session, mc: MonthClose, reason: str) -> None:
    if not reason:
        raise BusinessError("잠금을 푸는 사유를 넣어 주세요.")
    if mc.lock_at is None:
        raise BusinessError("잠긴 달이 아니에요.")
    mc.lock_at = None
    mc.note = f"잠금 해제: {reason}"
    audit.record(db, "unlock", "month_close", mc.id, summary=f"{mc.month} {reason}")


def fix_costs(db: Session, month: str) -> int:
    """원가 확정: 끝난 Job의 품목 원가를 남기고 완제품·구성품 Lot 단가로 고정한다.

    보충 Job(12/18)은 원 Job 원가가 확정된 뒤에만: 같은 실행이면 원 Job 다음에 확정한다."""
    n = 0
    now = clock.now()
    jobs = list(
        db.scalars(select(Job).where(Job.status.in_(("split", "running", "closed")))).unique()
    )
    jobs.sort(key=lambda j: (j.supplement_of_id is not None, j.id))  # 보충 Job은 맨 뒤
    for job in jobs:
        cost = job_cost(db, job)
        if not cost.done:
            continue
        if job.supplement_of_id is not None and not orig_fixed(db, job):
            continue  # 원 Job이 아직: 원 Job 확정 때 함께
        for ic in cost.items:
            if ic.piece is None or not ic.final_qty:
                continue
            e = ic.by_element
            snap = db.scalar(
                select(CostSnapshot).where(
                    CostSnapshot.job_id == job.id, CostSnapshot.item_id == ic.ji.item_id
                )
            )
            if snap is not None:
                continue  # 이미 확정 (다른 달)
            db.add(
                CostSnapshot(
                    month=month,
                    job_id=job.id,
                    order_line_id=ic.ji.order_line_id,
                    item_id=ic.ji.item_id,
                    qty=ic.final_qty,
                    **{k: e.get(k, ZERO) for k in ELEMENTS},
                    total=ic.total,
                    unit_cost=ic.unit_cost,
                    fixed_at=now,
                )
            )
            lot = db.scalar(select(StockLot).where(StockLot.lot_no == ic.piece.code))
            if lot is not None:
                unit = ic.unit_cost if ic.piece.status == "done" else ic.split_unit
                if job.supplement_of_id is not None:  # 보충분 = 원 Job 개당 원가, 넘는 것은 손실
                    base = orig_unit(db, job, ic.ji.item_id, done=ic.piece.status == "done")
                    if base is not None:
                        unit = min(base, unit)
                lot.unit_cost = unit
                _recost_picks(db, lot)
            n += 1
    db.flush()
    return n


def orig_fixed(db: Session, sup: Job) -> bool:
    """보충 Job의 원 Job 원가가 확정됐나 (분할 납품이면 모든 Lot)."""
    from app.domain.production import supplement

    src = supplement.root_of(db, sup)
    targets = [lot for lot in lots.lots_of(db, src) if lot.status != "cancelled"] or [src]
    return all(
        db.scalar(select(CostSnapshot.id).where(CostSnapshot.job_id == t.id).limit(1))
        for t in targets
    )


def orig_unit(db: Session, sup: Job, item_id: int, *, done: bool = True) -> Decimal | None:
    """보충 Job 품목의 원 Job 개당 원가 (분할 납품이면 Lot들 평균). 완성 양품이 없으면 None."""
    from app.domain.production import supplement

    src = supplement.root_of(db, sup)
    cost = job_cost(db, src)
    ics = [i for c in [cost, *cost.lots] for i in c.items if i.ji.item_id == item_id]
    if done:
        qty = sum((i.final_qty for i in ics), ZERO)
        total = sum((i.total for i in ics if i.final_qty), ZERO)
    else:  # 같은 판 구성품(속지): Split 배부 단가
        qty = sum((i.split_qty for i in ics), ZERO)
        total = sum((i.allocated for i in ics if i.split_qty), ZERO)
    return (total / qty).quantize(UNIT_PRICE_PLACES) if qty else None


def _recost_picks(db: Session, lot: StockLot) -> None:
    """원가 확정 전에 출하한 라인의 매출 원가를 확정 단가로 다시 매긴다."""
    lines = {
        p.line_id
        for p in db.scalars(select(ShipmentPick).where(ShipmentPick.stock_lot_id == lot.id))
    }
    for line_id in lines:
        sl = db.get(ShipmentLine, line_id)
        if sl is not None:
            sl.cost_amount = won(sum((p.qty * (p.lot.unit_cost or ZERO) for p in sl.picks), ZERO))


# ============================================================ 손실 원가 (설계서 12.1·12.4·14.3)

LOSS_KIND = {
    "die": "목형비 (발주서 무산)",
    "preorder": "선발주 남는 수량",
    "job": "취소된 Job (판비·가공비)",
    "supplement": "불량 보충 생산 (원 Job 원가를 넘는 부분)",
    "change": "변경 비용 (손실 처리)",
}
# 목형비 처리 중 손실이 되는 것 (12.4). 고객 청구는 청구하면 매출, 자산 보유는 다음 발주서에서
# 상각
DIE_LOSS_OPTIONS = ("company", "dispose")


@dataclass
class LossRow:
    kind: str  # die / preorder / job
    on: date
    ref: str  # 목형 작업 코드 / 발주서 번호
    customer: str
    label: str
    amount: Decimal
    note: str | None = None


def _die_row(db: Session, t: PrepTask) -> LossRow:
    req = db.get(DesignRequest, t.request_id) if t.request_id else None
    assert t.cost_decided_at is not None and t.cost_option is not None
    return LossRow(
        kind="die",
        on=clock.to_local(t.cost_decided_at).date(),
        ref=t.code,
        customer=req.customer.name if req else "-",
        label=f"{prod_rules.COST_OPTION[t.cost_option]}" + (f" · {req.code}" if req else ""),
        amount=won(t.cost or ZERO),
        note=t.cost_note,
    )


def losses(db: Session, month: str | None) -> list[LossRow]:
    """그달(없으면 전체 기간) 손실 원가: 무산 목형비, 선발주 남는 수량, 취소된 Job."""
    rows = [
        _die_row(db, t)
        for t in die.cost_decisions(db, month)
        if t.cost_option in DIE_LOSS_OPTIONS and t.cost
    ]
    for r in preorder.losses(db, month):
        order = db.get(SalesOrder, r.order_id)
        assert order is not None and r.loss_on is not None
        rows.append(
            LossRow(
                kind="preorder",
                on=r.loss_on,
                ref=order.code,
                customer=order.customer.name,
                label=f"{r.item.code} {material.named(r)} {r.written_off_qty:,.0f}{r.unit_code}",
                amount=won(r.loss_amount),
            )
        )
    rows += cancelled_job_losses(db, month)
    rows += supplement_losses(db, month)
    return sorted(rows, key=lambda r: (r.on, r.ref))


def cancelled_job_losses(
    db: Session, month: str | None, *, order_id: int | None = None
) -> list[LossRow]:
    """취소된 Job에서 이미 쓴 Split 전 비용(출력한 판, 인쇄·가공 실적) = 취소한 달 손실 (11.5).

    다시 출력·디자인 변경으로 버린 판은 Job 원가의 '손실 원가' 요소로 제품 원가에 들어가므로 빼고,
    Split까지 끝난 Job은 개체 Lot이 재고로 남으므로 대상이 아니다. order_id: 그 발주서의 Job만.
    """
    stmt = select(Job).where(Job.status == "cancelled", Job.cancelled_at.is_not(None))
    if order_id is not None:
        stmt = stmt.where(Job.order_id == order_id)
    out = []
    for job in db.scalars(stmt).unique():
        assert job.cancelled_at is not None
        on = clock.to_local(job.cancelled_at).date()
        if month and f"{on:%Y-%m}" != month:
            continue
        if db.scalar(select(PieceLot.id).where(PieceLot.job_id == job.id).limit(1)):
            continue
        common = [c for wo in job.work_orders for c in _wo_lines(db, wo, {}, post=False)]
        amount = sum((c.amount for c in common), ZERO)
        if not amount:
            continue
        plate = sum((c.amount for c in common if c.element in ("plate", "loss")), ZERO)
        out.append(
            LossRow(
                kind="job",
                on=on,
                ref=job.code,
                customer=job.order.customer.name,
                label=f"판비 {plate:,.0f}원 포함",
                amount=won(amount),
                note=job.hold_reason,
            )
        )
    return out


# ------------------------------------------------------------ 발주서 취소 손실 (12/23)


@dataclass
class PendingCost:
    """취소 뒤 아직 정하지 않은 비용: 누가 무엇을 정해야 하는지와 그 화면."""

    label: str
    note: str
    link: str | None = None
    perms: tuple[str, ...] = ()  # 링크를 열 수 있는 권한 (없으면 코드만 보여 준다)
    amount: Decimal | None = None


@dataclass
class OrderLosses:
    rows: list[LossRow] = field(default_factory=list)
    pending: list[PendingCost] = field(default_factory=list)

    @property
    def total(self) -> Decimal:
        return sum((r.amount for r in self.rows), ZERO)


def has_cancellation(db: Session, o: SalesOrder) -> bool:
    """취소 손실 탭을 보일지: 발주서 취소, 취소된 라인 또는 Job이 있으면."""
    if o.status == "cancelled" or any(ln.status == "cancelled" for ln in o.lines):
        return True
    return bool(
        db.scalar(select(Job.id).where(Job.order_id == o.id, Job.status == "cancelled").limit(1))
    )


def order_cancel_losses(db: Session, o: SalesOrder) -> OrderLosses:
    """발주서 취소로 생긴 손실을 발주서에서 본다 (12/23): 확정된 손실 + 아직 정할 것.

    확정 손실은 월 마감 손실 원가(losses)와 같은 계산을 이 발주서로 거른 것이고, 여기에 영업이
    넣은 '손실 처리' 변경 비용을 더한다.
    """
    from app.domain.material.permissions import PREORDER, SHEET_VIEW
    from app.domain.material.permissions import VIEW as PO_VIEW
    from app.domain.mes.permissions import OS_VIEW
    from app.domain.production import permissions as prod_perm
    from app.domain.sales import permissions as sales_perm
    from app.domain.sales import sheet_change

    out = OrderLosses()
    jobs = list(db.scalars(select(Job).where(Job.order_id == o.id).order_by(Job.code)).unique())
    job_ids = [j.id for j in jobs]
    cancelled = [j for j in jobs if j.status == "cancelled"]

    # 확정된 손실
    out.rows += cancelled_job_losses(db, None, order_id=o.id)
    if job_ids:
        for t in db.scalars(
            select(PrepTask)
            .where(PrepTask.job_id.in_(job_ids), PrepTask.cost_option.in_(DIE_LOSS_OPTIONS))
            .order_by(PrepTask.id)
        ):
            if t.cost and t.cost_decided_at is not None:
                out.rows.append(_die_row(db, t))
    for r in preorder.preorders(db, o.id):
        if r.loss_on is not None and r.loss_amount:
            out.rows.append(
                LossRow(
                    kind="preorder",
                    on=r.loss_on,
                    ref=o.code,
                    customer=o.customer.name,
                    label=f"{r.item.code} {material.named(r)} "
                    f"{r.written_off_qty:,.0f}{r.unit_code}",
                    amount=won(r.loss_amount),
                )
            )
    for c in sheet_change.costs_of_order(db, o.id):
        if c.kind == "loss":
            out.rows.append(
                LossRow(
                    kind="change",
                    on=c.occurred_on,
                    ref=o.code,
                    customer=o.customer.name,
                    label="변경 비용 (손실 처리)",
                    amount=won(c.amount),
                    note=c.note,
                )
            )
    out.rows.sort(key=lambda r: (r.on, r.ref))

    # 아직 정할 것
    for job in cancelled:
        for t in job.prep_tasks:
            if t.task_code == die.DIE and die.needs_cost_decision(t, None, job_cancelled=True):
                out.pending.append(
                    PendingCost(
                        f"목형 {t.code}",
                        "목형비 처리 결정 (고객 청구·회사 부담·자산 보유·폐기): 영업리더·경리리더",
                        f"/sales/requests/{t.request_id}"
                        if t.request_id
                        else "/design/dies?tab=cost",
                        (sales_perm.DESIGN_VIEW, sales_perm.REQUEST_EDIT, prod_perm.COST_DECIDE)
                        if t.request_id
                        else (sales_perm.DESIGN_VIEW, prod_perm.COST_DECIDE),
                        t.cost,
                    )
                )
            elif (
                t.task_code != die.DIE
                and t.ordered_at is not None
                and t.status not in ("done", "skipped")
            ):
                name = {"PP04": "박·형압판", "PP05": "수지판"}.get(t.task_code, t.task_code)
                out.pending.append(
                    PendingCost(
                        f"{name} {t.code}",
                        "발주한 판: 업체 취소 또는 받아서 보관 (비용이 생기면 변경 비용에 넣기)",
                        f"/production/jobs/{job.id}",
                        (prod_perm.JOB_VIEW,),
                        t.cost,
                    )
                )
        lines = db.scalars(
            select(PurchaseOrderLine).where(
                PurchaseOrderLine.job_id == job.id,
                PurchaseOrderLine.status.not_in(("done", "cancelled", "rejected")),
            )
        ).all()
        for po_id in dict.fromkeys(ln.po_id for ln in lines):
            po = db.get(PurchaseOrder, po_id)
            assert po is not None
            out.pending.append(
                PendingCost(
                    f"발주 {po.code} {po.partner.name}",
                    "원지·자재 발주: 구매 담당이 취소하거나 재고로 받기",
                    f"/purchase/orders/{po.id}",
                    (PO_VIEW, SHEET_VIEW),
                )
            )
        wo_ids = [wo.id for wo in job.work_orders]
        sent_cancelled = (
            db.scalars(
                select(OutsourceOrder).where(
                    OutsourceOrder.work_order_id.in_(wo_ids),
                    OutsourceOrder.status == "cancelled",
                    OutsourceOrder.sent_at.is_not(None),
                )
            ).all()
            if wo_ids
            else []
        )
        for os in sent_cancelled:
            out.pending.append(
                PendingCost(
                    f"외주 {os.code} {os.partner.name}",
                    "보낸 뒤 취소한 외주: 외주처 취소 비용이 있으면 변경 비용에 넣기",
                    f"/outsource/orders/{os.id}",
                    (OS_VIEW,),
                    os.amount or None,
                )
            )
    if o.status == "cancelled":
        for r in preorder.preorders(db, o.id):
            name = f"선발주 {r.item.code} {material.named(r)}"
            link = f"/sales/orders/{o.id}?tab=preorder"
            if r.matched_at is None:  # 12/23 전에 취소한 발주서
                out.pending.append(
                    PendingCost(
                        name,
                        f"{r.gross_qty:,.0f}{r.unit_code} 쓸 Job 없음: 선발주 탭에서 [취소 정리]",
                        link,
                        (sales_perm.VIEW, PREORDER),
                    )
                )
            elif r.leftover_qty > 0 and r.leftover_option == "stock":
                out.pending.append(
                    PendingCost(
                        name,
                        f"남는 {r.leftover_qty:,.0f}{r.unit_code}를 고객 재고로 둠: 쓸 일이 없으면 "
                        "선발주 탭에서 손실 처리로 (영업리더·경리리더)",
                        link,
                        (sales_perm.VIEW, PREORDER),
                    )
                )
    return out


def supplement_losses(db: Session, month: str | None) -> list[LossRow]:
    """부족분 보충 Job (12/18): 원가 확정한 달에, 보충 원가 − 원 Job 개당 원가 × 수량.

    보충분 재고는 원 Job 개당 원가로 잡혀 매출 원가로 가고, 넘는 부분만 여기서 손실."""
    stmt = (
        select(CostSnapshot, Job)
        .join(Job, CostSnapshot.job_id == Job.id)
        .where(Job.supplement_of_id.is_not(None))
    )
    if month:
        stmt = stmt.where(CostSnapshot.month == month)
    by_job: dict[int, tuple[Job, Decimal, list[CostSnapshot]]] = {}
    for snap, job in db.execute(stmt).all():
        lot_no = db.scalar(
            select(PieceLot.code).where(PieceLot.job_id == job.id, PieceLot.item_id == snap.item_id)
        )
        unit = db.scalar(select(StockLot.unit_cost).where(StockLot.lot_no == lot_no))
        extra = snap.total - (unit if unit is not None else snap.unit_cost) * snap.qty
        j, amt, snaps = by_job.get(job.id, (job, ZERO, []))
        by_job[job.id] = (j, amt + extra, [*snaps, snap])
    out = []
    for job, amount, snaps in by_job.values():
        if won(amount) <= 0:
            continue
        src = db.get(Job, job.supplement_of_id) if job.supplement_of_id else None
        y, m = snaps[0].month.split("-")
        out.append(
            LossRow(
                kind="supplement",
                on=date(int(y), int(m), 1),
                ref=job.code,
                customer=job.order.customer.name,
                label=f"원 Job {src.code if src else '-'} 부족분 보충",
                amount=won(amount),
                note=job.note,
            )
        )
    return out


def loss_total(db: Session, month: str | None) -> Decimal:
    return sum((r.amount for r in losses(db, month)), ZERO)


# ------------------------------------------------ 준비 비용 청구 (고객 청구 목형비 = 매출, 12.4)


@dataclass
class ChargeRow:
    task: PrepTask
    request: DesignRequest | None
    customer: str
    cost: Decimal  # 목형 제작비 (원가)

    @property
    def amount(self) -> Decimal:  # 청구 금액 (매출). 청구 전이면 0
        return self.task.billed_amount or ZERO


def _charge_row(db: Session, t: PrepTask) -> ChargeRow:
    req = db.get(DesignRequest, t.request_id) if t.request_id else None
    return ChargeRow(t, req, req.customer.name if req else "-", won(t.cost or ZERO))


def unbilled_charges(db: Session) -> list[ChargeRow]:
    """고객 청구로 정했지만 아직 청구하지 않은 목형비 (월과 상관없이 모두)."""
    stmt = select(PrepTask).where(PrepTask.cost_option == "charge", PrepTask.billed_on.is_(None))
    return [_charge_row(db, t) for t in db.scalars(stmt.order_by(PrepTask.cost_decided_at))]


def billed_charges(db: Session, month: str | None) -> list[ChargeRow]:
    """그달(없으면 전체) 청구한 준비 비용 = 매출."""
    stmt = select(PrepTask).where(PrepTask.billed_on.is_not(None))
    if month:
        start, end = _span(month)
        stmt = stmt.where(PrepTask.billed_on >= start, PrepTask.billed_on < end)
    return [_charge_row(db, t) for t in db.scalars(stmt.order_by(PrepTask.billed_on))]


def bill_charge(
    db: Session,
    task: PrepTask,
    user_id: int | None,
    *,
    amount: Decimal | None = None,
    on: date | None = None,
) -> None:
    """고객 청구로 정한 목형비를 청구한다 → 청구일의 매출 (금액 기본 = 제작비). 청구서 발행."""
    if task.cost_option != "charge":
        raise BusinessError("고객 청구로 정한 목형비만 청구할 수 있어요.")
    if task.billed_on is not None:
        raise BusinessError("이미 청구했어요.")
    amount = won(amount if amount is not None else (task.cost or ZERO))
    if amount <= 0:
        raise BusinessError("청구 금액을 넣어 주세요.")
    day = on or clock.today()
    period.ensure_open(db, day, "준비 비용 청구")
    task.billed_on, task.billed_amount, task.billed_by = day, amount, user_id
    audit.record(
        db, "bill", "prep_task", task.id, summary=f"{task.code} 목형비 청구 {amount:,.0f}원 ({day})"
    )


# ============================================================ 손익 리포트 (발주서·고객·제품군별)


@dataclass
class PnlRow:
    key: str
    label: str
    revenue: Decimal = ZERO
    cost: Decimal = ZERO
    qty: Decimal = ZERO
    # 품목별만 (변경 검토 2.6, 12/14): 단 면적 × 조로 배부했다면의 매출 원가. 같은 품목만
    # 앉힌 판·구매품은 실제와 같다. compared = 단 면적 비교가 실제로 들어간 출하가 있다
    compare_cost: Decimal = ZERO
    compared: bool = False

    @property
    def profit(self) -> Decimal:
        return self.revenue - self.cost

    @property
    def compare_profit(self) -> Decimal:
        return self.revenue - self.compare_cost

    @property
    def margin(self) -> Decimal | None:
        return (self.profit / self.revenue * 100).quantize(Decimal("0.1")) if self.revenue else None


def shipped_lines(db: Session, month: str | None = None) -> list[tuple[ShipmentLine, Shipment]]:
    stmt = (
        select(ShipmentLine, Shipment)
        .join(Shipment, ShipmentLine.shipment_id == Shipment.id)
        .where(Shipment.status == "confirmed")
    )
    if month:
        start, end = _span(month)
        stmt = stmt.where(Shipment.ship_date >= start, Shipment.ship_date < end)
    return [(sl, sh) for sl, sh in db.execute(stmt.order_by(Shipment.ship_date)).all()]


GROUPS = {"order": "발주서별", "customer": "고객별", "group": "제품군별", "item": "품목별"}


def _compare_cost(db: Session, sl: ShipmentLine, cache: dict[int, JobCost]) -> tuple[Decimal, bool]:
    """출하 라인의 단 면적 기준 매출 원가: Lot마다 비교 개당 원가 × 수량 (없으면 실제 단가)."""
    total, used = ZERO, False
    for p in sl.picks:
        unit = p.lot.unit_cost
        piece = db.scalar(select(PieceLot).where(PieceLot.code == p.lot.lot_no))
        if piece is not None:
            job = db.get(Job, piece.job_id)
            if job is not None:
                if job.id not in cache:
                    cache[job.id] = job_cost(db, job)
                ic = next((i for i in cache[job.id].items if i.piece is piece), None)
                if ic is not None and ic.compare_unit_cost is not None:
                    unit, used = ic.compare_unit_cost, True
                elif ic is not None and unit is None:
                    unit = ic.unit_cost
        total += p.qty * (unit if unit is not None else lot_unit_cost(db, None, p.lot.item))
    return (won(total) if used else (sl.cost_amount or ZERO)), used


def pnl(db: Session, month: str | None, by: str) -> list[PnlRow]:
    rows: dict[str, PnlRow] = {}
    cache: dict[int, JobCost] = {}
    for sl, sh in shipped_lines(db, month):
        order = db.get(SalesOrder, sh.order_id)
        assert order is not None
        if by == "item":
            key, label = str(sl.item_id), f"{sl.item.code} {sl.item.name}"
            r = rows.setdefault(key, PnlRow(key, label))
            cmp, used = _compare_cost(db, sl, cache)
            r.compare_cost += cmp
            r.compared = r.compared or used
        elif by == "customer":
            key, label = str(sh.customer_id), sh.customer.name
        elif by == "group":
            tags = " ".join(item_tags(sl.item))
            key = tags or sl.item.sub_category or sl.item.category
            label = key
        else:
            key, label = order.code, f"{order.code} · {sh.customer.name}"
        r = rows.setdefault(key, PnlRow(key, label))
        r.revenue += sl.amount
        r.cost += sl.cost_amount or ZERO
        r.qty += sl.qty
    stmt = (
        select(ShipmentCharge, Shipment)
        .join(Shipment, ShipmentCharge.shipment_id == Shipment.id)
        .where(Shipment.status == "confirmed")
    )
    if month:
        start, end = _span(month)
        stmt = stmt.where(Shipment.ship_date >= start, Shipment.ship_date < end)
    for ch, sh in db.execute(stmt).all():  # 개발비·고객 청구: 매출만 (원가 없음)
        order = db.get(SalesOrder, sh.order_id)
        assert order is not None
        if by == "customer":
            key, label = str(sh.customer_id), sh.customer.name
        elif by in ("group", "item"):
            key = label = "거래명세표 청구 항목"
        else:
            key, label = order.code, f"{order.code} · {sh.customer.name}"
        rows.setdefault(key, PnlRow(key, label)).revenue += ch.amount
    for c in billed_charges(db, month):  # 준비 비용 청구: 매출 = 청구 금액, 원가 = 목형 제작비
        if by == "customer" and c.request is not None:
            key, label = str(c.request.customer_id), c.customer
        elif by in ("group", "item"):
            key = label = "준비 비용 청구"
        else:
            key = c.task.code
            label = f"{c.task.code} 목형비 청구 · {c.customer}"
        r = rows.setdefault(key, PnlRow(key, label))
        r.revenue += c.amount
        r.cost += c.cost
        r.compare_cost += c.cost
    return sorted(rows.values(), key=lambda r: r.revenue, reverse=True)
