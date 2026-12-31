"""공정 금액 (12/31, 가이드 3단계): 새 칸이 비면 예전 식, 구간·장당 최저·세팅비·환산도수."""

from decimal import Decimal as D

import pytest

from app.calc import process_price as pp
from app.calc.plate import die_press

W = pp.Work(sheets=3000, qty=6000, area=D("0.5"), plates=4, colors=4)


def _amount(rate: pp.Rate, work: pp.Work = W) -> D:
    return pp.charge(rate, work).amount


@pytest.mark.parametrize(
    ("basis", "qty"),
    [("sheet", 3000), ("ea", 6000), ("plate", 4), ("sheet_color", 12000), ("m2", 1500)],
)
def test_plain_rate_is_old_formula(basis: pp.Basis, qty: int) -> None:
    rate = pp.Rate(basis, D(10), base_fee=D(500), min_charge=D(100))
    c = pp.charge(rate, W)
    assert (c.amount, c.qty, c.at_min) == (500 + 10 * qty, qty, False)
    low = pp.charge(pp.Rate(basis, D(10), min_charge=D(999999)), W)
    assert (low.amount, low.at_min) == (999999, True)


def test_steps_and_linear_tiers() -> None:
    tiers = (pp.Tier(D(1000), D(40)), pp.Tier(D(5000), D(20)))
    assert _amount(pp.Rate("sheet", D(0), tiers=tiers)) == 3000 * 40
    # 1,000매 40원 ~ 5,000매 20원 사이 3,000매 = 30원
    assert _amount(pp.Rate("sheet", D(0), tiers=tiers, tier_linear=True)) == 3000 * 30
    # 첫 구간보다 적으면 첫 구간 단가, 담당자가 넣은 단가가 먼저
    few = pp.Work(sheets=100, qty=100)
    assert _amount(pp.Rate("sheet", D(0), tiers=tiers), few) == 4000
    assert _amount(pp.Rate("sheet", D(0), tiers=tiers, fixed_price=D(5))) == 15000


def test_min_unit_and_setup() -> None:
    rate = pp.Rate("m2", D(10), min_unit=D(8), min_charge=D(20000), setup_fee=D(7000))
    assert _amount(rate) == 24000 + 7000  # 장당 최저 8원 × 3,000매, 세팅비는 따로 더함
    assert _amount(rate, pp.Work(100, 100, D("0.5"))) == 20000 + 7000


def test_print_faces_and_spot_only_min() -> None:
    faces = (pp.Face(4, 1), pp.Face(1))
    w = pp.Work(3000, 6000, D("0.5"), faces=faces)
    rate = pp.Rate("ream_equiv", D(1000), tier_basis="ream", per_face=True)
    # 6연 × (4도 + 별색 1 = 환산 6도) + 6연 × 1도
    assert _amount(rate, w) == 6000 * 6 + 6000 * 1
    alone = pp.Rate("sheet_equiv", D(1), per_face=True, spot_only_min={2: D(150000)})
    assert _amount(alone, pp.Work(3000, 0, faces=(pp.Face(0, 2),))) == 150000
    assert pp.parse_spot_only("3:250000, 4:400000") == {3: 250000, 4: 400000}
    # 면을 나눠 계산하지 않는 줄에 뒷면이 비어도 금액은 하나
    assert _amount(pp.Rate("sheet_equiv", D(2), equiv_colors=2, min_charge=D(1)), w) == 12000


@pytest.mark.parametrize(
    ("size", "press"),
    [((1020, 720), "dg"), ((910, 1270), "hl"), ((1271, 910), "out"), ((1700, 1200), "out")],
)
def test_die_press(size: tuple[int, int], press: str) -> None:
    assert die_press(size, (None, None)) == press
