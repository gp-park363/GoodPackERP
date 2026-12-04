from decimal import Decimal

import pytest

from app.core.units import UnitConversionError, convert, round_qty

F = {("REAM", "SHT"): Decimal(500), ("BDL", "EA"): Decimal(50)}


def test_forward_and_inverse() -> None:
    assert convert(Decimal(2), "REAM", "SHT", F) == Decimal(1000)
    assert convert(Decimal(1000), "SHT", "REAM", F) == Decimal("2.000")
    assert convert(Decimal(1), "SHT", "REAM", F) == Decimal("0.002")


def test_same_unit() -> None:
    assert convert(Decimal("1.5"), "EA", "EA", F) == Decimal("1.5")


def test_missing_factor() -> None:
    with pytest.raises(UnitConversionError):
        convert(Decimal(1), "KG", "EA", F)


def test_round_half_up() -> None:
    assert round_qty(Decimal("0.0005")) == Decimal("0.001")
