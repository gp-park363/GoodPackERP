"""견적 산출 (설계서 13.2). 기댓값은 손으로 검산한 값이다.

실제 견적 3~5건 검산(진행 계획 6.1, 미팅 자료 1,900개 642,800원)은 입력값을 받으면 여기에 추가한다.
"""

from decimal import Decimal as D

import pytest

from app.calc import quote

# 6.4 합판 구성의 외박스: 2UP, 배부 75%, 수율 0.951(4.5), 여분 1매
BOX = quote.QuoteInput(
    qty=1900,
    up=2,
    yield_=D("0.951"),
    spare_sheets=1,
    sheet_price=D(180),
    allocation_ratio=D("0.75"),
    plates=5,  # 앞면 4도 + 별색 1 (7.5)
    plate_price=D(15000),
    processes=[
        quote.ProcessCost("OP01 인쇄", D(30000), D(25), D(0), "sheet", pre_split=True),
        quote.ProcessCost("OP02 무광", D(0), D(40), D(50000), "sheet", pre_split=True),
        quote.ProcessCost("OP07 접착", D(10000), D(20), D(0), "ea", pre_split=False),
    ],
    margin_rate=D("0.2"),
)


def test_estimate_breakdown() -> None:
    r = quote.estimate(BOX)
    assert r.sheets == 1000  # 1,900 ÷ 2 ÷ 0.951 → 999 + 여분 1
    assert r.material == D(135000)  # 1,000 × 180 × 0.75
    assert r.plate == D(56250)  # 5 × 15,000 × 0.75
    # OP01 (30,000 + 25 × 1,000) × 0.75 = 41,250
    # OP02 최소 정산 50,000 (> 40 × 1,000) × 0.75 = 37,500
    # OP07 Split 후 → 배부 없음: 10,000 + 20 × 1,900 = 48,000
    assert [ln.amount for ln in r.process_lines] == [D(41250), D(37500), D(48000)]
    assert r.process == D(126750)
    assert r.cost == D(318000)
    assert r.unit_cost == D("167.37")
    assert r.unit_price == D(201)  # 318,000 ÷ 1,900 × 1.2 = 200.84 → 올림
    assert r.amount == D(381900)


def test_liner_allocated_by_area_like_sheet() -> None:
    """합지 원단도 원지처럼 시트 수 × 단가 × 배부 비율 (원지 180 + 원단 260)."""
    r = quote.estimate(quote.QuoteInput(**{**BOX.__dict__, "liner_price": D(260)}))
    assert r.material == D(330000)  # 1,000 × (180 + 260) × 0.75
    assert r.cost == D(318000) + D(195000)


def test_fixed_cost_raises_unit_price_for_small_qty() -> None:
    """판비·기본비는 고정비라 수량이 적을수록 개당 단가가 커진다 (13.2)."""
    prices = [
        quote.estimate(quote.QuoteInput(**{**BOX.__dict__, "qty": n})).unit_price
        for n in (1000, 3000, 5000)
    ]
    assert prices == sorted(prices, reverse=True)


def test_components_and_included_prep_cost() -> None:
    r = quote.estimate(
        quote.QuoteInput(
            qty=1000,
            up=1,
            yield_=D(1),
            spare_sheets=0,
            sheet_price=D(100),
            component_unit_cost=D("12.5"),  # 속지 2장 × 5 + 스티커 2.5
            prep_cost_included=D(200000),  # 목형비 단가 포함
        )
    )
    assert (r.material, r.component, r.prep) == (D(100000), D(12500), D(200000))
    assert r.unit_price == D(313)  # 312,500 ÷ 1,000 → 올림


def test_invalid_input() -> None:
    with pytest.raises(ValueError):
        quote.estimate(quote.QuoteInput(**{**BOX.__dict__, "qty": 0}))
    with pytest.raises(ValueError):
        quote.estimate(quote.QuoteInput(**{**BOX.__dict__, "allocation_ratio": D("1.1")}))


def test_accessory_ratio_zero() -> None:
    """부속품 (12/15, 3.9 R2): 배부 0 → 시트·판은 본체 몫, Split 뒤 공정만 이 줄에."""
    r = quote.estimate(quote.QuoteInput(**{**BOX.__dict__, "allocation_ratio": D(0)}))
    assert r.material == 0 and r.plate == 0


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1000,3000,5000", [1000, 3000, 5000]),
        ("1,000 / 3,000 / 5,000", [1000, 3000, 5000]),
        ("5000 1000 1000", [1000, 5000]),
        ("1,900", [1900]),
        ("1,000, 3,000", [1000, 3000]),  # 화면이 보여 주던 꼴 (12/15)
    ],
)
def test_parse_tiers(text: str, expected: list[int]) -> None:
    assert quote.parse_tiers(text) == expected


@pytest.mark.parametrize("text", ["", "0", "abc", "1000,-5"])
def test_parse_tiers_invalid(text: str) -> None:
    with pytest.raises(ValueError):
        quote.parse_tiers(text)
