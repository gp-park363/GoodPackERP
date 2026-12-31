"""box_cals 단가를 담을 칸과 표 (12/31, 가이드 1단계)."""

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.domain.masterdata.models import (
    Equipment,
    Partner,
    ProcessRate,
    ProcessRateTier,
    SheetPrice,
    SheetPriceSize,
)


def test_rate_defaults_from_db(db: Session) -> None:
    """새 칸을 모르고 넣은 줄도 지금 식과 같은 값으로 채워진다."""
    rate_id = db.scalar(
        text(
            "INSERT INTO process_rate (process_code, unit_code, base_fee, unit_price, min_charge,"
            " is_active) VALUES ('OP05', 'SHT', 0, 25, 0, true) RETURNING id"
        )
    )
    r = db.get(ProcessRate, rate_id)
    assert r is not None
    assert (r.setup_fee, r.spot_fee, r.special_fee) == (0, 0, 0)
    assert (r.tier_basis, r.tier_linear, r.needs_price) == ("sheet", False, False)
    assert r.press is None and r.material is None and r.tiers == []


def test_rate_tiers_sorted_and_deleted_together(db: Session) -> None:
    r = ProcessRate(process_code="OP05", unit_code="SHT", unit_price=Decimal(25), press="dg")
    r.tiers = [
        ProcessRateTier(start=Decimal(5000), unit_price=Decimal(23)),
        ProcessRateTier(start=Decimal(0), unit_price=Decimal(25)),
    ]
    db.add(r)
    db.flush()
    db.expire(r)
    assert [t.start for t in r.tiers] == [0, 5000]
    rate_id = r.id
    db.delete(r)
    db.flush()
    left = select(func.count()).where(ProcessRateTier.rate_id == rate_id)
    assert db.scalar(left) == 0


def test_sheet_price_sizes(db: Session) -> None:
    v = Partner(code="VT901", name="전지 시험", kind="supply")
    db.add(v)
    db.flush()
    p = SheetPrice(
        partner_id=v.id, category="P", paper_type="ART", gsm=150, price_unit="KG",
        unit_price=Decimal("984.2"), valid_from=date(2026, 1, 1), variant_margin=50,
    )  # fmt: skip
    p.sizes = [SheetPriceSize(sheet_length=788, sheet_width=1091)]
    db.add(p)
    db.flush()
    db.expire(p)
    assert [(s.sheet_length, s.sheet_width, s.no_flip) for s in p.sizes] == [(788, 1091, False)]


@pytest.mark.parametrize(
    "values", [{"press": "xx"}, {"material": "xx"}, {"ply": "xx"}, {"tier_basis": "xx"}]
)
def test_rate_rejects_unknown_condition(db: Session, values: dict[str, str]) -> None:
    db.add(ProcessRate(process_code="OP05", unit_code="SHT", **values))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def test_equipment_press_is_dg_or_hl(db: Session) -> None:
    """한계 초과(out)는 단가 조건에만 있고 설비 판형은 대국전·하드롱뿐."""
    db.add(Equipment(code="ZZ990001", name="판형 시험", press="out"))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()
