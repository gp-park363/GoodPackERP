"""누적 수율·로스 역산 (설계서 4.5).

    필요 투입량 = 목표 양품량 ÷ Π(1 − 공정별 로스율)   (시트 단위 활성 공정만)

어떤 공정을 넣을지(OP00 소부 제외 등)는 호출하는 쪽이 정한다. 여기서는 로스율 목록만 받는다.
"""

from collections.abc import Iterable
from decimal import ROUND_HALF_UP, Decimal

from app.calc import ceil_int


def cumulative_yield(loss_rates: Iterable[Decimal], decimals: int | None = None) -> Decimal:
    """누적 수율 = Π(1 − 로스율).

    decimals: 누적 수율을 반올림할 소수 자리. 설계서 7.5 예시는 0.951(3자리)로 계산한다.
    None이면 반올림하지 않는다. 어느 쪽으로 할지는 미확정 → 설정 calc.yield_decimals.
    """
    y = Decimal(1)
    for rate in loss_rates:
        if not (Decimal(0) <= rate < Decimal(1)):
            raise ValueError(f"로스율은 0 이상 1 미만이어야 해요: {rate}")
        y *= Decimal(1) - rate
    if decimals is not None:
        y = y.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)
    return y


def required_input(good_qty: Decimal | int, yield_: Decimal) -> int:
    """목표 양품량을 얻기 위한 투입량 (올림)."""
    if yield_ <= 0:
        raise ValueError("누적 수율은 0보다 커야 해요")
    return ceil_int(Decimal(good_qty) / yield_)
