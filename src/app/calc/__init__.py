"""순수 계산 함수 (개발 계획 1장 원칙 2, 7장).

- DB·화면을 모른다. 입력은 값, 출력은 값. Decimal만 쓴다 (float 금지).
- 설계서 예시값이 테스트 기댓값이다 (tests/unit/test_calc.py).
- 반올림·기본값처럼 아직 확정되지 않은 규칙은 인자로 받는다.
  서비스가 core.setting 값을 읽어 넘긴다 (예: 누적 수율 자리수 calc.yield_decimals).
"""

from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal

RATIO_PLACES = Decimal("0.000001")  # 비율 NUMERIC(9,6)
UNIT_PRICE_PLACES = Decimal("0.0001")  # 단가 NUMERIC(14,4)
WON = Decimal(1)  # 금액 NUMERIC(14,0)


def ceil_int(x: Decimal) -> int:
    return int(x.to_integral_value(rounding=ROUND_CEILING))


def floor_int(x: Decimal) -> int:
    return int(x.to_integral_value(rounding=ROUND_FLOOR))


def ratio(x: Decimal) -> Decimal:
    return x.quantize(RATIO_PLACES, rounding=ROUND_HALF_UP)


__all__ = ["RATIO_PLACES", "UNIT_PRICE_PLACES", "WON", "ceil_int", "floor_int", "ratio"]
