"""단위·환산 (설계서 3.3, 개발 계획 4.1: 수량은 NUMERIC(14,3) + unit_code 쌍).

- 단위 목록은 `unit` 테이블(코드표)에 둔다. 단위가 늘어도 코드 변경 없이 추가한다.
- 품목과 무관한 환산(1연 = 500매)은 `unit_conversion`, 품목별 환산(1속 = 50EA)은
  M1 기준정보의 `item_unit_conversion`에 둔다. 계산은 아래 순수 함수로 한다.
"""

from collections.abc import Mapping
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import Boolean, ForeignKey, Integer, Numeric, Text, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.core.db import AuditMixin, Base

QTY_DECIMALS = 3  # NUMERIC(14,3)


class Unit(AuditMixin, Base):
    __tablename__ = "unit"

    code: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)  # 화면 표시: 매, 연, EA …
    description: Mapped[str | None] = mapped_column(Text)
    decimals: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # 화면·반올림 자리
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class UnitConversion(AuditMixin, Base):
    """1 from_unit = factor to_unit (품목 무관)."""

    __tablename__ = "unit_conversion"

    from_unit: Mapped[str] = mapped_column(ForeignKey("unit.code"), primary_key=True)
    to_unit: Mapped[str] = mapped_column(ForeignKey("unit.code"), primary_key=True)
    factor: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)


# 초기 데이터 (마이그레이션에서 넣는다). 코드는 영문 대문자, 화면에는 name.
SEED_UNITS: list[tuple[str, str, str, int]] = [
    ("SHT", "매", "시트 1장", 0),
    ("REAM", "연", "원지 500매", 3),
    ("PLATE", "판", "인쇄판 1장", 0),
    ("EA", "EA", "개체 1개", 0),
    ("BDL", "속", "결속 1묶음(N EA, 품목별)", 0),
    ("M2", "㎡", "면적", 3),
    ("KG", "kg", "중량", 3),
]
SEED_CONVERSIONS: list[tuple[str, str, Decimal]] = [("REAM", "SHT", Decimal(500))]


class UnitConversionError(Exception):
    pass


Factors = Mapping[tuple[str, str], Decimal]


def convert(qty: Decimal, from_unit: str, to_unit: str, factors: Factors) -> Decimal:
    """수량 환산. 정방향이 없으면 역방향 계수로 나눈다. 결과는 소수 3자리 반올림."""
    if from_unit == to_unit:
        return qty
    if (f := factors.get((from_unit, to_unit))) is not None:
        result = qty * f
    elif (f := factors.get((to_unit, from_unit))) is not None:
        result = qty / f
    else:
        raise UnitConversionError(f"{from_unit} → {to_unit} 환산 계수가 없어요")
    return round_qty(result)


def round_qty(qty: Decimal, decimals: int = QTY_DECIMALS) -> Decimal:
    return qty.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)


def load_factors(db: Session) -> dict[tuple[str, str], Decimal]:
    return {(c.from_unit, c.to_unit): c.factor for c in db.scalars(select(UnitConversion))}
