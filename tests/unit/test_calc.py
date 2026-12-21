"""calc/ 1차 (개발 계획 7장): 설계서 예시값을 그대로 기댓값으로 쓴다."""

from decimal import Decimal as D

import pytest

from app.calc import allocation, job, layout, loss

# 설계서 4.5: OP01 2%, OP02 1%, OP05 1.5%, OP06 0.5%
LOSSES = [D("0.02"), D("0.01"), D("0.015"), D("0.005")]
YIELD = loss.cumulative_yield(LOSSES, decimals=3)

# 설계서 6.4: L00105001201, 시트 800×1100
LAYOUT = [  # 박스 2조 + 같은 판 속지(부속품) 4조
    layout.LayoutLine("F001050002300", up=2, piece_area=D("0.30")),
    layout.LayoutLine("I001050005100", up=4, piece_area=D("0.05"), component=True),
]


# ------------------------------------------------------------ 4.5 누적 수율·로스 역산


def test_cumulative_yield_example() -> None:
    assert D("0.951") == YIELD


def test_cumulative_yield_unrounded() -> None:
    assert loss.cumulative_yield(LOSSES) == D("0.950868765")


def test_rounding_rule_changes_result() -> None:
    """수율 반올림 여부가 투입 시트를 바꾼다 → 설정(calc.yield_decimals)으로 둔 이유."""
    exact = loss.cumulative_yield(LOSSES)
    assert job.required_sheets(1900, 2, YIELD) == 999
    assert job.required_sheets(1900, 2, exact) == 1000


def test_required_input_example() -> None:
    # 950 ÷ 0.951 = 998.9 → 올림 999 (설계서 "≒ 1,000매")
    assert loss.required_input(D(950), YIELD) == 999


def test_no_loss_processes() -> None:
    assert loss.cumulative_yield([]) == D(1)


@pytest.mark.parametrize("rate", [D("-0.01"), D(1), D("1.5")])
def test_invalid_loss_rate(rate: D) -> None:
    with pytest.raises(ValueError):
        loss.cumulative_yield([rate])


# ------------------------------------------------------------ 6.1·6.4 판 구성 면적·사용률·배부 비율


def test_layout_example() -> None:
    r = layout.analyze(800, 1100, LAYOUT)
    assert r.sheet_area == D("0.88")
    assert r.effective_area == D("0.80")
    assert r.total_up == 6
    assert r.utilization == D("0.909091")  # 90.9%
    assert [x.occupied_area for x in r.lines] == [D("0.60"), D("0.20")]
    # 한 품목 + 그 부속품: 품목 100%, 부속품 0% (변경 검토 2.6)
    assert [x.allocation_ratio for x in r.lines] == [D(1), D(0)]
    assert [x.compare_ratio for x in r.lines] == [None, None]  # 같은 품목만이면 비교 없음


def test_layout_allocates_by_jo_and_compares_side_area() -> None:
    # 변경 검토 2.6 예시: A박스 세트(A박스 2조 + A패딩 4조) + B박스 1조
    lines = [
        layout.LayoutLine("A박스", up=2, side_area=layout.side_area(200, 150, 80)),
        layout.LayoutLine("A패딩", up=4, component=True),
        layout.LayoutLine("B박스", up=1, side_area=layout.side_area(300, 200, 100)),
    ]
    r = layout.analyze(800, 1100, lines)
    assert [x.allocation_ratio for x in r.lines] == [D("0.666667"), D(0), D("0.333333")]
    assert [x.compare_ratio for x in r.lines] == [D("0.528302"), D(0), D("0.471698")]
    assert r.utilization is None  # 칼사이즈가 없으면 사용률을 계산하지 않는다


def test_side_area() -> None:
    assert layout.side_area(200, 150, 80) == D("0.056")  # (200 + 150) × 2 × 80 mm²
    assert layout.side_area(200, 150, None) is None  # 고가 없는 평판


def test_compare_needs_every_side_area() -> None:
    lines = [
        layout.LayoutLine("A", up=2, side_area=D("0.05")),
        layout.LayoutLine("B", up=1),
    ]
    r = layout.analyze(800, 1100, lines)
    assert [x.allocation_ratio for x in r.lines] == [D("0.666667"), D("0.333333")]
    assert [x.compare_ratio for x in r.lines] == [None, None]


def test_layout_over_sheet_is_flagged() -> None:
    r = layout.analyze(500, 500, LAYOUT)
    assert r.utilization is not None and r.utilization > 1
    assert "시트 면적" in r.warnings[0]


def test_layout_needs_lines() -> None:
    with pytest.raises(ValueError):
        layout.analyze(800, 1100, [])


# ------------------------------------------------------------ 6.2 세트 UP 비율 검증


def test_set_ratio_matches_bom() -> None:
    # 박스 2UP, 속지 4UP, 구성품 속지 2EA → 일치
    assert layout.check_set_ratio(parent_up=2, component_up=4, bom_qty=D(2)) is None


def test_set_ratio_mismatch_warns() -> None:
    msg = layout.check_set_ratio(parent_up=2, component_up=3, bom_qty=D(2))
    assert msg is not None and "4조" in msg


# ------------------------------------------------------------ 7.5 투입 시트·판 수


def test_job_input_sheets_example() -> None:
    demands = [
        job.ItemDemand("F001050002300", required_qty=1900, up=2),
        job.ItemDemand("I001050005100", required_qty=3800, up=4),
    ]
    plan = job.plan_input(demands, YIELD, spare_sheets=1)
    assert [x.required_sheets for x in plan.items] == [999, 999]
    assert plan.input_sheets == 1000


def test_plate_count_example() -> None:
    # 앞면 4도 + 별색 1도 → 5판
    assert job.plate_count([job.PrintSide(process_colors=4, spot_colors=1)]) == 5
    assert job.plate_count([job.PrintSide(4, 1), job.PrintSide(1, 0)]) == 6


# ------------------------------------------------------------ 7.4 예상 생산·초과 수량


def test_expected_and_overrun_example() -> None:
    # (1000 − 1) × 2 × 0.951 = 1,900.098 → 1,900EA (개체는 내림)
    assert job.expected_qty(1000, 1, 2, YIELD) == 1900
    assert job.expected_qty(1000, 1, 4, YIELD) == 3800


def test_mixed_layout_overrun() -> None:
    # 이종 합판: 시트가 가장 많이 필요한 품목에 맞춰지고 나머지는 초과 생산 (7.5)
    demands = [
        job.ItemDemand("A", required_qty=1900, up=2),
        job.ItemDemand("B", required_qty=1000, up=4),
    ]
    plan = job.plan_input(demands, YIELD, spare_sheets=1)
    b = plan.items[1]
    assert b.expected_qty == 3800 and b.overrun_qty == 2800
    assert b.overrun_ratio == D("2.8")


# ------------------------------------------------------------ 12.2 공동원가 배부


def test_allocation_by_area_example() -> None:
    # 400만원, 75:25 → 외박스 300만원(1,500원/EA), 속지 100만원(250원/EA)
    amounts = allocation.allocate(D(4_000_000), [D("0.75"), D("0.25")])
    assert amounts == [D(3_000_000), D(1_000_000)]
    assert allocation.unit_cost(amounts[0], 2000) == D(1500)
    assert allocation.unit_cost(amounts[1], 4000) == D(250)


def test_allocation_by_count_example() -> None:
    # 개체 수 1:2 → 133만원 / 267만원, 둘 다 667원/EA (설계서 표는 반올림 표시)
    amounts = allocation.allocate(D(4_000_000), [D(2000), D(4000)])
    assert amounts == [D(1_333_333), D(2_666_667)]
    assert sum(amounts) == D(4_000_000)
    assert round(allocation.unit_cost(amounts[0], 2000)) == 667
    assert round(allocation.unit_cost(amounts[1], 4000)) == 667


def test_allocation_keeps_total_with_many_parts() -> None:
    amounts = allocation.allocate(D(100), [D(1)] * 3)
    assert sum(amounts) == D(100) and sorted(amounts) == [D(33), D(33), D(34)]


def test_allocation_rejects_zero_weights() -> None:
    with pytest.raises(ValueError):
        allocation.allocate(D(100), [D(0), D(0)])
