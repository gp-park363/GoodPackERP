"""칼사이즈·시트 크기·여분 (12/31, 가이드 7-2). 기준값은 box_cals 원본(JS) 400건."""

import json
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest

from app.calc import cutting, plate, spare
from app.calc.process_price import Face
from app.calc.sheet_fit import is_double_wall

CASES = json.loads(
    (Path(__file__).parents[1] / "golden" / "cases.json").read_text(encoding="utf-8")
)
BOX = {
    "A형": "BT05", "B형-엇갈린맞뚜껑": "BT03", "B형-마주보는맞뚜껑": "BT02",
    "B형-십자조립": "BT13", "B형-삼면접착": "BT01", "G형": "BT04",
}  # fmt: skip


def test_same_as_box_cals() -> None:
    assert len(CASES) == 400
    for i, c in enumerate(CASES):
        _same(i, c)


def _same(i: int, c: dict[str, Any]) -> None:
    shape = cutting.SHAPES[BOX[c["type"]]]
    flute = c["board"][1] if c["board"] else None
    length, width, height = (D(str(c["dims"][k])) for k in "LWH")
    b = cutting.blank(shape, length, width, height, flute=flute, both_sides=c["combo"] == "double")
    # 딱 0.5mm로 끝나면 원본의 소수 오차로 1mm 다를 수 있다
    assert all(abs(x - y) <= 1 for x, y in zip(b.grid(*c["grid"]), c["blank"], strict=True)), i
    spec = cutting.SheetSpec(
        paper=c["paper"] is not None,
        board=c["board"] is not None,
        back_paper=c["paper2"] is not None,
        flute=flute,
        double_wall=bool(c["board"]) and is_double_wall(c["board"][0]),
        laminated="라미" in (c["coating"] or ""),
        printed=c["print"] is not None,
    )
    sheet, liner, back = cutting.sheet_sizes(
        c["blank"][0], c["blank"][1], c["press"], spec, swap=shape in cutting.SWAP_GRAIN
    )
    got = [list(x) if x else None for x in (sheet, liner, back)]
    assert got == [c["sheet"] or c["liner"], c["liner"] if c["sheet"] else None, c["back"]], i


def test_limits_shared_with_plate() -> None:
    """단가의 판형(calc/plate.py)과 배치의 판형이 같은 한계를 쓴다."""
    for size in ((1020, 720), (1021, 720), (910, 1270), (1271, 910)):
        want = plate.die_press(size, (None, None))
        assert cutting.die_press(*size) == want
    assert cutting.die_press(1631, 900) is None  # 외주 한계도 넘으면 배치하지 않는다


def test_candidates_and_pair() -> None:
    a = cutting.blank("B_CROSS", D(80), D(40), D(120))
    spec = cutting.SheetSpec(paper=True, board=False, printed=True)
    all_ = cutting.candidates(a, "B_CROSS", spec)
    assert all_ and all(cutting.die_press(c.blank_length, c.blank_width) for c in all_)
    pairs = cutting.pair_choices(a, cutting.blank("B_CROSS", D(60), D(30), D(90)), "B_CROSS", spec)
    assert (1, 1) in pairs
    one = pairs[1, 1][0]
    turned = cutting.flip(one, "B_CROSS", spec)
    assert (turned.blank_length, turned.blank_width) == (one.blank_width, one.blank_length)


def test_cannot_calculate() -> None:
    with pytest.raises(cutting.CuttingError):
        cutting.blank("B_CROSS", D(80), D(40), None)
    with pytest.raises(cutting.CuttingError):
        cutting.blank("G", D(100), D(80), D(90))  # 고가 폭보다 큼


def test_spare() -> None:
    plain = spare.SpareWork(up=2, prints=[Face(4)])
    assert spare.paper_spare(3000, plain) == 200  # 1.5묶음 → 반올림 2묶음 × 100매
    hard = spare.SpareWork(up=2, hardrong=True, prints=[Face(4, 1)])
    assert spare.paper_spare(3000, hard, 250) == 750  # 1.5 + 1 + 별색 0.5 = 3묶음 × 250매
    # 원단: 0.5% 15매 + 5매 + 톰슨 (20 + 1,000매마다 5매)
    assert spare.board_spare(3000, spare.SpareWork(up=2, thomson=True)) == 45
    assert spare.paper_spare(0, plain) == spare.board_spare(0, plain) == 0
    assert (spare.round_up(1201, 250), spare.round_up(1201, None)) == (1250, 1201)
