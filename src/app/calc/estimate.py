"""새 견적 산출 (box_cals에서 옮김, 12/31 가이드 7-2).
옛 견적 줄은 calc/quote.py (마진 식이 다르다, 10단계에서 정리).

    시트 수   = 올림(수량 ÷ 조 ÷ 누적 수율) + 여분 시트
    자재비    = 시트 수 × (원지 단가 + 합지 원단 단가 + 뒤 원지 단가) × 배부 비율 ※ 원단도
    판비      = 판 수 × 판 단가 × 배부 비율                     ※ 고정비 (오프셋)
    공정비    = Σ (가공비 + 원료비) × (Split 전 공정이면 배부 비율)
      가공비  = calc.process_price (구간·장당 최저·세팅비가 없으면 MAX(기본비 + 단가 × 수량, 최소))
      원료비  = 원료비 단가 × 원료 기준 수량 (v1.4 3.4: 잉크·접착제 등은 재고 대신 원료비)
      과금·원료 기준 수량: 매 = 시트 수, 매×도수 = 시트 수 × 도수, ㎡ = 시트 수 × 시트 면적,
                         판 = 판 수, EA = 수량
    구성비    = 개당 구성품·부속품 원가 × 수량 + 부속·포장·수작업 (고정 / 개당 / 매당 / 포장 박스당)
    제조원가  = 자재비 + 판비 + 공정비 + 구성비 (+ 단가 포함 준비 비용)
    견적단가  = 올림(제조원가 ÷ 수량 ÷ (1 − 목표 마진율))        → 원 단위 (12/30 결정)
    견적금액  = 견적단가 × 수량

금액 반올림: 항목별 원 단위 반올림(HALF_UP), 단가는 원 단위 올림 (손해 보지 않는 쪽).
반올림 기준이 바뀌면 여기만 고친다 (실제 견적 3~5건 검산 후 확정, 진행 계획 6.1).
"""

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from decimal import ROUND_HALF_UP, Decimal

from app.calc import ceil_int
from app.calc.job import required_sheets
from app.calc.plate import DG
from app.calc.process_price import Basis, Face, Rate, Work, basis_qty, charge, won

ZERO = Decimal(0)


@dataclass(frozen=True, kw_only=True)
class ProcessCost(Rate):
    """공정단가표 한 줄을 견적에 쓰는 형태로."""

    label: str
    pre_split: bool  # Split 전 공정 → 판 구성 배부 비율을 곱한다
    on_board: bool = False  # 원단에 바로 찍는 인쇄 (여분도 찍는다)
    material_price: Decimal = ZERO  # 원료비 단가
    material_basis: Basis | None = None


@dataclass(frozen=True)
class Extra:
    """부속·포장·수작업 한 줄 (box_cals의 부속품·카톤·수작업)."""

    label: str
    basis: str  # fixed 고정 / ea 개당 / sheet 매당 / pack 포장 박스당
    price: Decimal
    pack_qty: int | None = None  # 포장 박스 하나에 드는 개수
    share: bool = True  # 안 전체의 몫을 배부 비율로 나눔 (박스를 고른 줄은 False)


@dataclass(frozen=True)
class Pad:
    """박스 속지·패드 한 줄. 시트 = 올림(수량 × 장수 ÷ 조)."""

    label: str
    per_box: int
    price: Decimal  # 개당 가공비 또는 구매 단가
    up: int = 0  # 0이면 구매
    sheet_price: Decimal = ZERO

    def sheets(self, qty: int) -> int:
        return ceil_int(Decimal(qty * self.per_box) / self.up) if self.up else 0

    def amount(self, qty: int) -> Decimal:
        return self.price * qty * self.per_box + self.sheet_price * self.sheets(qty)


@dataclass(frozen=True)
class QuoteInput:
    qty: int
    up: int
    yield_: Decimal  # 누적 수율 (Split 전 시트 공정 로스)
    spare_sheets: int
    sheet_price: Decimal  # 시트 1매 단가 (원지: 연 단가 ÷ 500, 원단: 매·㎡ 환산)
    liner_price: Decimal = Decimal(0)  # 합지 원단 1매 단가 (합지 공정이 있을 때)
    allocation_ratio: Decimal = Decimal(1)  # 판 구성 시 이 품목의 배부 비율
    plates: int = 0
    plate_price: Decimal = Decimal(0)  # 판재 + 출력
    processes: Sequence[ProcessCost] = ()
    component_unit_cost: Decimal = Decimal(0)  # 속지·부속품 개당 원가 합
    prep_cost_included: Decimal = Decimal(0)  # 단가에 포함하는 준비 비용 (미결 20)
    freight: Decimal = Decimal(0)  # 운송비 (수량 구간마다 한 번, 배부 비율로 나눈 몫, 12/30)
    press: str = DG  # 판형 (대국전·하드롱)
    faces: Sequence[Face] = ()  # 앞·뒤 인쇄
    back_price: Decimal = Decimal(0)  # 뒤 원지 1매 단가
    back_area: Decimal | None = None
    extras: Sequence[Extra] = ()
    margin_rate: Decimal = Decimal(0)
    # 종이값에만 더하는 매수 (시트, 합지 원단, 뒤 원지). 공정은 필요한 매수로 계산한다
    extra_sheets: tuple[int, int, int] = (0, 0, 0)
    sheets: int = 0  # 함께 앉힌 것 때문에 더 찍는 매수까지 (비우면 이 수량에 필요한 만큼)
    pads: Sequence[Pad] = ()  # 이 박스의 속지·패드
    colors: int = 0  # 인쇄 도수 합 (앞·뒤 도수 + 별색)
    sheet_area: Decimal = Decimal(0)  # 시트 1매 면적 ㎡


@dataclass(frozen=True)
class ProcessLine:
    label: str
    qty: Decimal  # 과금 수량
    amount: Decimal  # 가공비 + 원료비
    material: Decimal = Decimal(0)  # 그중 원료비
    material_qty: Decimal = Decimal(0)
    unit_price: Decimal = Decimal(0)  # 적용 단가 (구간을 고른 뒤)
    note: str = ""  # 계산 근거


@dataclass(frozen=True)
class QuoteResult:
    qty: int
    sheets: int
    material: Decimal
    plate: Decimal
    process: Decimal
    raw_material: Decimal  # 공정비 중 원료비
    component: Decimal
    prep: Decimal
    cost: Decimal  # 제조원가
    unit_cost: Decimal  # 개당 원가 (소수 둘째 자리)
    unit_price: Decimal  # 견적단가 (원)
    amount: Decimal  # 견적금액
    process_lines: list[ProcessLine]
    freight: Decimal = Decimal(0)  # 운송비
    extra_lines: list[tuple[str, Decimal]] = field(
        default_factory=list
    )  # 구성비 중 부속·포장·수작업


def _extra(x: Extra, qty: int, sheets: int, ratio: Decimal) -> Decimal:
    if x.basis == "ea":  # 이 박스 수량만큼
        return x.price * qty
    if x.basis == "pack":
        return x.price * ceil_int(Decimal(qty) / x.pack_qty) if x.pack_qty else ZERO
    n = Decimal(sheets) if x.basis == "sheet" else Decimal(1)
    return x.price * n * (ratio if x.share else Decimal(1))


def estimate(q: QuoteInput) -> QuoteResult:
    if q.qty <= 0:
        raise ValueError("수량은 0보다 커야 해요")
    # 0은 부속품 (12/15, 3.9 R2): 시트·판·Split 전 공정은 본체가 지고, 그 뒤 공정만 이 줄에
    if not (Decimal(0) <= q.allocation_ratio <= Decimal(1)):
        raise ValueError("배부 비율은 0 이상 1 이하여야 해요")
    sheets = max(required_sheets(q.qty, q.up, q.yield_), q.sheets) + q.spare_sheets
    ratio = q.allocation_ratio
    if not (ZERO <= q.margin_rate < 1):
        raise ValueError("마진율은 0% 이상 100% 미만이어야 해요")
    prices = (q.sheet_price, q.liner_price, q.back_price)
    extra = sum((n * p for n, p in zip(q.extra_sheets, prices, strict=True)), ZERO)
    material = won((sheets * sum(prices, ZERO) + extra) * ratio)
    plate = won(q.plates * q.plate_price * ratio)
    lines: list[ProcessLine] = []

    work = Work(
        sheets=sheets,
        qty=q.qty,
        area=q.sheet_area,
        plates=q.plates,
        colors=q.colors,
        press=q.press,
        faces=q.faces,
        back_area=q.back_area,
    )
    for p in q.processes:
        share = ratio if p.pre_split else Decimal(1)
        # 원단에 바로 찍는 인쇄는 여분도 찍는다 (box_cals 수지인쇄)
        spare = q.extra_sheets[1 if q.liner_price else 0] if p.on_board else 0
        c = charge(p, replace(work, sheets=sheets + spare) if spare else work)
        by = p.material_basis if p.material_price else None
        mq = basis_qty(by, work) if by else ZERO
        mat = won(p.material_price * mq * share)
        amt = won(c.amount * share) + mat
        lines.append(ProcessLine(p.label, c.qty, amt, mat, mq, c.unit_price, c.note))
    process = sum((ln.amount for ln in lines), Decimal(0))
    raw_material = sum((ln.material for ln in lines), Decimal(0))
    extras = [(x.label, won(_extra(x, q.qty, sheets, ratio))) for x in q.extras]
    extras += [(x.label, won(x.amount(q.qty))) for x in q.pads]
    component = won(q.component_unit_cost * q.qty) + sum((a for _, a in extras), ZERO)
    prep = won(q.prep_cost_included)
    freight = won(q.freight)
    cost = material + plate + process + component + prep + freight
    unit_cost = (cost / q.qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    unit_price = Decimal(ceil_int(cost / q.qty / (1 - q.margin_rate)))
    return QuoteResult(
        qty=q.qty,
        sheets=sheets,
        material=material,
        plate=plate,
        process=process,
        raw_material=raw_material,
        component=component,
        prep=prep,
        cost=cost,
        unit_cost=unit_cost,
        unit_price=unit_price,
        amount=unit_price * q.qty,
        process_lines=lines,
        freight=freight,
        extra_lines=extras,
    )


def pallet_count(qty: int, per_bundle: int | None, bundles: int | None) -> int | None:
    """파렛트 수 = 올림(수량 ÷ 박스당 개수 ÷ 파렛트당 박스 수). 포장 수량을 모르면 None."""
    if not per_bundle or not bundles:
        return None
    return ceil_int(Decimal(qty) / per_bundle / bundles)
