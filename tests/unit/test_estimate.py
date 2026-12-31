"""새 견적 산출 (12/31, 가이드 7-2). 기댓값은 손으로 검산한 값이다."""

from dataclasses import replace
from decimal import Decimal as D

import pytest

from app.calc import estimate as est
from app.calc import process_price as pp

# 2,000개 ÷ 2조 = 1,000매, 합판에서 이 박스 몫 75%
BASE = est.QuoteInput(
    qty=2000,
    up=2,
    yield_=D(1),
    spare_sheets=0,
    sheet_price=D(180),
    allocation_ratio=D("0.75"),
    plates=4,
    plate_price=D(15000),
    processes=[
        est.ProcessCost("sheet", D(40), min_charge=D(50000), label="코팅", pre_split=True),
        est.ProcessCost("ea", D(20), base_fee=D(10000), label="접착", pre_split=False),
    ],
    margin_rate=D("0.2"),
    sheet_area=D("0.5"),
)


def test_breakdown_and_margin_on_price() -> None:
    r = est.estimate(BASE)
    assert (r.sheets, r.material, r.plate) == (1000, 135000, 45000)
    assert [ln.amount for ln in r.process_lines] == [37500, 50000]
    assert [ln.note for ln in r.process_lines] == [
        "40원 × 1,000매 = 40,000 → 최소 50,000",
        "10,000 + 20원 × 2,000개",
    ]
    assert r.cost == 267500
    assert r.unit_price == 168  # 267,500 ÷ 2,000 ÷ (1 − 0.2) = 167.19 → 올림
    with pytest.raises(ValueError):
        est.estimate(replace(BASE, margin_rate=D(1)))


def test_sheets_from_shared_plate_and_bought_extra() -> None:
    # 함께 앉힌 박스 때문에 1,200매를 찍고, 종이는 시트 100매·뒤 원지 50매를 더 산다
    r = est.estimate(
        replace(BASE, sheets=1200, back_price=D(100), extra_sheets=(100, 0, 50), processes=())
    )
    assert r.sheets == 1200
    assert r.material == (1200 * 280 + 100 * 180 + 50 * 100) * D("0.75")


def test_print_on_board_counts_spare() -> None:
    on = est.ProcessCost("sheet", D(10), label="수지인쇄", pre_split=True, on_board=True)
    r = est.estimate(
        replace(BASE, extra_sheets=(100, 0, 0), processes=[on, replace(on, on_board=False)])
    )
    assert [ln.amount for ln in r.process_lines] == [8250, 7500]


def test_extras_and_pads() -> None:
    r = est.estimate(
        replace(
            BASE,
            processes=(),
            extras=[
                est.Extra("고정", "fixed", D(10000)),
                est.Extra("이 박스만", "fixed", D(10000), share=False),
                est.Extra("끈", "ea", D(3)),
                est.Extra("매당", "sheet", D(2)),
                est.Extra("카톤", "pack", D(550), pack_qty=300),
            ],
            pads=[est.Pad("속지", 2, D(5), up=8, sheet_price=D(200)), est.Pad("구매", 1, D(7))],
        )
    )
    assert [a for _, a in r.extra_lines] == [
        7500, 10000, 6000, 1500, 3850,  # 카톤 7개
        120000, 14000,  # 속지 4,000장 × 5원 + 종이 500매 × 200원
    ]  # fmt: skip
    assert r.component == 162850


def test_raw_material_shared() -> None:
    p = est.ProcessCost(
        "sheet", D(10), label="인쇄", pre_split=True, material_price=D(4), material_basis="m2"
    )
    line = est.estimate(replace(BASE, processes=[p])).process_lines[0]
    assert (line.material_qty, line.material, line.amount) == (500, 1500, 9000)


def test_two_side_lamination() -> None:
    """양면합지: 1차 + 2차(양면 단가 × 할증, 뒤 원지 면적), 최소는 1차 + 2차 + 추가 공임."""
    two = pp.Rate("m2", D(110), min_charge=D(70000))
    one = pp.Rate(
        "m2", D(80), min_charge=D(60000), second=two, second_rate=D("1.5"), second_setup=D(20000)
    )
    many = pp.charge(one, pp.Work(10000, 10000, D("0.5"), back_area=D("0.6")))
    assert (many.amount, many.at_min) == (400000 + 660000 * D("1.5"), False)
    few = pp.charge(one, pp.Work(100, 100, D("0.5"), back_area=D("0.6")))
    assert (few.amount, few.at_min) == (150000, True)
    assert "최소 150,000" in few.note


def test_front_and_back_as_two_lines() -> None:
    w = pp.Work(1000, 1000, D("0.5"), faces=(pp.Face(4), pp.Face(1, area=D("0.4"))))
    p = pp.Rate("sheet_equiv", D(10), per_face=True)
    assert [pp.charge(replace(p, face=i), w).amount for i in (0, 1)] == [40000, 10000]
    assert pp.charge(p, w).note == "앞 10원 × 4도 × 1,000매 / 뒤 10원 × 1도 × 1,000매"
    by_area = pp.Rate("m2", D(100), per_face=True)
    assert pp.charge(by_area, w).amount == 50000 + 40000


def test_standard_unit_ignores_typed_price() -> None:
    p = pp.Rate("sheet", D(1), tiers=(pp.Tier(D(1000), D(40)),), fixed_price=D(5))
    assert pp.standard_unit(p, 3000, D("0.5"), "dg") == 40


@pytest.mark.parametrize("text", ["", "0/0", "1/0", "가"])
def test_parse_ratio(text: str) -> None:
    assert pp.parse_ratio("135 / 99") == D(135) / D(99)
    with pytest.raises(ValueError):
        pp.parse_ratio(text)
