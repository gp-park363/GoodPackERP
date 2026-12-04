"""Job 투입 시트·판 수 (설계서 7.5), 예상 생산·초과 수량 (7.4).

품목별 필요 시트 = 올림( 필요 수량 ÷ UP ÷ 누적 수율 )
Job 투입 시트   = MAX(품목별 필요 시트) + 여분 시트
Job 계획 판 수  = Σ 인쇄면별 도수 (CMYK + 별색)
예상 생산 수량  = (투입 시트 − 여분) × UP × 누적 수율   → 개체는 내림
"""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from app.calc import ceil_int, floor_int, ratio


@dataclass(frozen=True)
class ItemDemand:
    item: str
    required_qty: int  # 필요 수량 (EA)
    up: int


@dataclass(frozen=True)
class ItemPlan:
    item: str
    required_qty: int
    up: int
    required_sheets: int  # 이 품목만 보면 필요한 시트
    expected_qty: int  # Job 투입 시트 기준 예상 생산
    overrun_qty: int  # 예상 − 필요
    overrun_ratio: Decimal  # 초과 ÷ 필요 (경고 기준 비교용, 미결 17)


@dataclass(frozen=True)
class InputPlan:
    input_sheets: int  # Job 투입 시트 (여분 포함)
    spare_sheets: int
    items: list[ItemPlan]


def required_sheets(required_qty: int, up: int, yield_: Decimal) -> int:
    if up <= 0:
        raise ValueError("UP은 0보다 커야 해요")
    if yield_ <= 0:
        raise ValueError("누적 수율은 0보다 커야 해요")
    return ceil_int(Decimal(required_qty) / up / yield_)


def expected_qty(input_sheets: int, spare_sheets: int, up: int, yield_: Decimal) -> int:
    return floor_int(Decimal(input_sheets - spare_sheets) * up * yield_)


def plan_input(demands: Sequence[ItemDemand], yield_: Decimal, spare_sheets: int) -> InputPlan:
    if not demands:
        raise ValueError("품목 수요가 없어요")
    if spare_sheets < 0:
        raise ValueError("여분 시트는 0 이상이어야 해요")
    sheets = [required_sheets(d.required_qty, d.up, yield_) for d in demands]
    input_sheets = max(sheets) + spare_sheets
    items = []
    for d, s in zip(demands, sheets, strict=True):
        exp = expected_qty(input_sheets, spare_sheets, d.up, yield_)
        over = exp - d.required_qty
        items.append(
            ItemPlan(
                item=d.item,
                required_qty=d.required_qty,
                up=d.up,
                required_sheets=s,
                expected_qty=exp,
                overrun_qty=over,
                overrun_ratio=ratio(Decimal(over) / d.required_qty)
                if d.required_qty
                else Decimal(0),
            )
        )
    return InputPlan(input_sheets=input_sheets, spare_sheets=spare_sheets, items=items)


@dataclass(frozen=True)
class PrintSide:
    process_colors: int  # CMYK 도수
    spot_colors: int = 0  # 별색 도수


def plate_count(sides: Sequence[PrintSide]) -> int:
    """오프셋 계획 판 수 = Σ 인쇄면별 도수. 외주 인쇄(소부 포함 관행, 미결 6)면 호출하지 않는다."""
    return sum(s.process_colors + s.spot_colors for s in sides)
