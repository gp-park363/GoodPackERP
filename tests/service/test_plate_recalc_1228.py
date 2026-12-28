"""판의 시트 면적·칼사이즈 면적·사용률·총 조·배부 비율이 앉은 제품을 바꿀 때마다 반영된다 (12/28).

앞에는 품목 화면(등록·수정·견적품)에서 고친 판 사양, 같은 판 구성품 넣기·빼기, 견적 구성품 빼기가
다시 계산되지 않았다.
"""

from decimal import Decimal as D
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.domain.masterdata import service as md
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Item, Layout
from app.domain.sales import service as sales

pytestmark = pytest.mark.db
BOX = "F001050002300"


def _snap(db: Session, lay: Layout) -> tuple[Any, ...]:
    db.flush()
    db.refresh(lay)
    lines = sorted((ln.item_id, ln.up, ln.allocation_ratio, ln.compare_ratio) for ln in lay.lines)
    return (lay.sheet_area, lay.effective_area, lay.utilization, lay.total_up, lines)


def _fresh(db: Session, lay: Layout) -> None:
    """저장된 값 = 지금 다시 계산한 값."""
    stored = _snap(db, lay)
    md.recalc_layout(db, lay)
    assert stored == _snap(db, lay)


def test_plate_numbers_follow_seated_products(db: Session) -> None:
    assert seed_demo(db)
    box = db.scalar(select(Item).where(Item.code == BOX))
    assert box is not None
    spec = {
        "customer_id": box.customer_id,
        "procurement": "make",
        "base_sheet_item_id": box.base_sheet_item_id,
        "sheet_length": 788,
        "sheet_width": 545,
        "blank_length": 400,
        "blank_width": 300,
    }
    it = md.create_item(
        db, "F", {"name": "점검 박스", "length": 100, "width": 80, "height": 50, **spec},
        allow_duplicate=True,
    )  # fmt: skip
    lay = it.plate
    assert lay is not None
    _fresh(db, lay)
    assert lay.sheet_area and lay.utilization  # 등록하자마자 면적·사용률
    md.update_item(db, it, {"sheet_length": 700, "sheet_width": 500}, allow_duplicate=True)
    _fresh(db, lay)
    assert lay.sheet_area == D("0.35")
    md.update_item(db, it, {"blank_length": 350, "blank_width": 250}, allow_duplicate=True)
    _fresh(db, lay)
    assert lay.utilization == D("0.25")
    it2 = md.create_item(
        db, "F", {"name": "점검 박스2", "customer_id": box.customer_id, "procurement": "make",
                  "length": 60, "width": 40, "height": 30},
        allow_duplicate=True, plate=lay, up=2,
    )  # fmt: skip
    _fresh(db, lay)
    assert lay.total_up == 3
    md.update_item(db, it2, {"length": 90}, allow_duplicate=True)  # 단 면적 비교 비율
    _fresh(db, lay)
    pad = md.create_item(
        db, "I", {"name": "점검 패드", "customer_id": box.customer_id, "procurement": "make",
                  "length": 90, "width": 70},
        allow_duplicate=True, plate=lay, up=2,
    )  # fmt: skip
    md.add_component(db, it, {"child_item_id": pad.id, "qty": D(2), "packing": "separate"})
    _fresh(db, lay)
    assert next(ln for ln in lay.lines if ln.item_id == pad.id).allocation_ratio == 0
    comp = next(c for c in md.components(db, it.id) if c.child_item_id == pad.id)
    md.delete_component(db, comp)
    _fresh(db, lay)
    assert next(ln for ln in lay.lines if ln.item_id == pad.id).allocation_ratio > 0

    # 견적: 새 판 제품, 같은 판 새 구성품 넣기·빼기, 판 사양 고치기
    q = sales.create_quote(db, {"customer_id": box.customer_id})
    qi = md.create_item(
        db, "F", {"name": "견적 점검", "length": 100, "width": 80, "height": 50, **spec},
        allow_duplicate=True, quote_code=q.code, quote_id=q.id,
    )  # fmt: skip
    qln = sales.add_quote_line(db, q, qi.id)
    qlay = qi.plate
    assert qlay is not None
    _fresh(db, qlay)
    child = sales.create_quote_component(
        db, q, qln, {"name": "견적 패드", "length": 90, "width": 70}, D(2), "separate",
        same_plate=True, up=2,
    )  # fmt: skip
    _fresh(db, qlay)
    assert qlay.total_up == 3
    qc = next(c for c in md.components(db, qi.id) if c.child_item_id == child.id)
    sales.remove_quote_component(db, q, qln, qc.id)
    _fresh(db, qlay)
    assert qlay.total_up == 1
    md.update_item(db, qi, {"sheet_length": 700, "sheet_width": 500}, allow_duplicate=True)
    _fresh(db, qlay)


def test_box_area_next_to_knife_area(db: Session) -> None:
    """박스 면적 = Σ (장 + 폭) × 2 × 고 × 조 (고 없으면 장 × 폭), 박스 사용률 = ÷ 시트 (12/28)."""
    assert seed_demo(db)
    box = db.scalar(select(Item).where(Item.code == BOX))
    assert box is not None
    it = md.create_item(
        db, "F",
        {"name": "면적 박스", "customer_id": box.customer_id, "procurement": "make",
         "base_sheet_item_id": box.base_sheet_item_id, "sheet_length": 1000, "sheet_width": 1000,
         "length": 200, "width": 100, "height": 50},
        allow_duplicate=True,
    )  # fmt: skip
    lay = it.plate
    assert lay is not None
    pad = md.create_item(
        db, "I", {"name": "면적 패드", "customer_id": box.customer_id, "procurement": "make",
                  "length": 100, "width": 100},
        allow_duplicate=True, plate=lay, up=2,
    )  # fmt: skip
    _fresh(db, lay)
    got = md.layout_box_area(lay)
    # 박스 (200 + 100) × 2 × 50 = 0.03㎡ × 1조, 패드 100 × 100 = 0.01㎡ × 2조
    assert got.area == D("0.0500") and got.ratio == D("0.05") and not got.missing
    md.update_item(db, it, {"height": 100}, allow_duplicate=True)
    _fresh(db, lay)
    assert md.layout_box_area(lay).area == D("0.0800")
    md.update_item(db, pad, {"length": None, "width": None}, allow_duplicate=True)
    _fresh(db, lay)
    assert md.layout_box_area(lay).missing == ["면적 패드"]
