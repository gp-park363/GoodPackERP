"""공동원가 배부 (설계서 12.2).

    품목 배부액   = Job 공동원가 × 배부 비율
    품목 개당 원가 = 품목 배부액 ÷ 품목 양품 수량

배부 기준(점유 면적 / 시트 / 개체 수)은 미결 16 → 설정 costing.allocation_basis.
여기서는 가중치만 받는다: 면적 기준이면 점유 면적, 개체 수 기준이면 수량.
"""

from collections.abc import Sequence
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal

from app.calc import UNIT_PRICE_PLACES, WON


def allocate(total: Decimal, weights: Sequence[Decimal]) -> list[Decimal]:
    """원 단위로 나누고, 끝전은 소수점 아래가 큰 순서로 1원씩 준다 (합계가 항상 total)."""
    weight_sum = sum(weights, Decimal(0))
    if weight_sum <= 0 or any(w < 0 for w in weights):
        raise ValueError("배부 가중치는 0 이상이고 합이 0보다 커야 해요")
    exact = [total * w / weight_sum for w in weights]
    floored = [x.quantize(WON, rounding=ROUND_FLOOR) for x in exact]
    remainder = int(total.quantize(WON) - sum(floored, Decimal(0)))
    order = sorted(range(len(exact)), key=lambda i: exact[i] - floored[i], reverse=True)
    for i in order[:remainder]:
        floored[i] += 1
    return floored


def unit_cost(amount: Decimal, good_qty: int) -> Decimal:
    """개당 원가 (단가 소수 4자리). 불량품 원가는 같은 품목의 양품이 흡수한다."""
    if good_qty <= 0:
        raise ValueError("양품 수량이 0이면 개당 원가를 계산할 수 없어요")
    return (amount / good_qty).quantize(UNIT_PRICE_PLACES, rounding=ROUND_HALF_UP)
