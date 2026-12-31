"""칼사이즈·시트 규격 제안 (box_cals에서 옮김, 12/31 가이드 7-2).
7-3의 새 견적부터 쓴다.

견적용 추정값이다. 목형실이 확정한 칼선이 기준이며 이 값으로 목형을 확정하지 않는다.

    칼사이즈 = 박스 형태 × 장·폭·고 × 재질 → 1조, m×n 배치
    판형     = 칼사이즈 1020×720 이하 대국전(dg), 넘으면 하드롱(hl)
               A·EB·BB·BA골에 인쇄한 원지를 합지하면 크기와 상관없이 하드롱
    시트     = 칼사이즈 + 여유(짧은 변·긴 변), 인쇄기·골판지 최소 크기로 보정

계산은 Decimal, 화면에 나가는 크기는 mm 정수 (0.5는 올림).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from decimal import ROUND_FLOOR, Decimal
from itertools import pairwise

from app.calc.plate import DG, DIE_MAX_DG, DIE_MAX_HL, HL, PRINT_MAX_DG
from app.calc.sheet_fit import board_fit

GAP = 5  # 조 사이 간격 mm
MIN_DIM = 10
MAX_GRID = 20

OUT = "out"
PRESS_LABEL = {DG: "대국전", HL: "하드롱", OUT: "외주"}
# 칼사이즈 한계 (긴 변, 짧은 변). 외주 한계는 배치를 찾을 때만 쓴다. 단가는 하드롱을 넘으면 모두
# 「한계 초과」 (calc/plate.py)
DIE_LIMIT = {DG: DIE_MAX_DG, HL: DIE_MAX_HL, OUT: (1630, 1180)}
# 인쇄 용지 (긴 변, 짧은 변)
PRINT_MAX = {DG: PRINT_MAX_DG, HL: (1440, 1030)}
PRINT_MIN = {DG: (545, 364), HL: (850, 550)}
MAX_COLORS = {DG: 6, HL: 8}
LAMINATE_MAX = (1300, 1000)  # 합지 원지
PAPER_ONLY_MAX = (1280, 910)  # 원지만 쓰는 박스 (톰슨)
HEAVY_FLUTES = ("A", "EB", "BB", "BA")

# 박스 유형 코드(코드표 box_type) → 형태
SHAPES = {
    "BT05": "A",
    "BT03": "B_CROSS",  # 엇갈린 맞뚜껑
    "BT02": "B_FACE",  # 마주보는 맞뚜껑
    "BT13": "B_XLOCK",  # 십자조립
    "BT01": "B_THREE",  # 삼면접착
    "BT04": "G",
    "BT14": "PAD",
}
SWAP_GRAIN = ("B_CROSS", "B_FACE", "B_XLOCK", "B_THREE")  # 결 방향을 바꿔 앉히는 형태


# 형태 → 고를 수 있는 재질 (첫 값이 처음 값). box_cals 화면의 재질 목록과 같다
PAPER, DOUBLE_E = "paper", "E2"
_B_MATERIALS = (PAPER, "board")
MATERIALS = {
    "A": (PAPER, "E", "B", "A", "EB", "BB", "BA"),
    "B_CROSS": _B_MATERIALS,
    "B_FACE": _B_MATERIALS,
    "B_XLOCK": _B_MATERIALS,
    "B_THREE": _B_MATERIALS,
    "G": ("E", DOUBLE_E, "B", "EB", PAPER),
    **dict.fromkeys(("PAD", "PAD_L", "PAD_W"), _B_MATERIALS),  # 패드 (결 상관없음·장·폭 방향)
}


def material_label(shape: str, material: str) -> str:
    if material == PAPER:
        return "마니라 (원지만)"
    if material == "board":
        return "골판지"
    if material == DOUBLE_E:
        return "E골 양면합지"
    return "EB(=A)골" if (shape, material) == ("G", "EB") else f"{material}골"


def material_flutes(shape: str, material: str) -> tuple[str, ...]:
    """재질로 쓸 수 있는 원단 골. F·G골은 E골과 같은 값으로 계산한다."""
    if material == PAPER:
        return ()
    if material == "board":
        return ("A", "B", "E", "EB", "BB", "BA")
    if material == DOUBLE_E:
        return ("E",)
    return ("EB", "A") if (shape, material) == ("G", "EB") else (material,)


class CuttingError(ValueError):
    """이 박스로는 칼사이즈를 계산할 수 없음 (이유가 메시지)."""


def mm(x: Decimal) -> int:
    """JS Math.round와 같은 반올림 (0.5 올림)."""
    return int((x + Decimal("0.5")).to_integral_value(rounding=ROUND_FLOOR))


def fits(length: int, width: int, limit: tuple[int, int]) -> bool:
    return max(length, width) <= limit[0] and min(length, width) <= limit[1]


def piecewise(x: Decimal, pts: Sequence[tuple[Decimal | int, Decimal | int]]) -> Decimal:
    """구간 직선 보간. 양 끝을 넘으면 끝 값."""
    if x <= pts[0][0]:
        return Decimal(pts[0][1])
    if x >= pts[-1][0]:
        return Decimal(pts[-1][1])
    for (x1, y1), (x2, y2) in pairwise(pts):
        if x1 <= x <= x2:
            return Decimal(y1) + (Decimal(y2) - Decimal(y1)) * (x - Decimal(x1)) / (
                Decimal(x2) - Decimal(x1)
            )
    raise AssertionError


# ---------------------------------------------------------------- 형태마다 1조 칼사이즈

GLUE = {  # 풀바리
    False: ((0, 10), (100, 15), (200, 15), (300, 20)),
    True: ((0, 15), (100, 20), (200, 25), (300, 30)),
}
TUCK = {  # 뚜껑 꽂음
    False: ((0, 10), (200, 20), (300, 25)),
    True: ((0, 15), (200, 20), (300, 25), (400, 30)),
}
A_OFFSET = {"E": 2, "B": 3, "A": 5, "EB": 5, "BB": 7, "BA": 8}
# G형 재질 → 종이두께, 이중, 꽂힘부 여유
G_SPEC = {
    "paper": (Decimal(1), 0, Decimal("1.5")),
    "E": (Decimal(2), 5, Decimal(2)),
    "E2": (Decimal("2.5"), 6, Decimal(2)),  # E골 양면합지
    "B": (Decimal(3), 8, Decimal(2)),
    "EB": (Decimal(5), 12, Decimal(2)),  # A골도 같은 값
}


@dataclass(frozen=True)
class Blank:
    """1조 칼사이즈와 m×n 배치 규칙."""

    width: Decimal  # 가로 (장 방향)
    height: Decimal  # 세로
    across: Callable[[int], Decimal]
    down: Callable[[int], Decimal]

    def grid(self, m: int, n: int) -> tuple[int, int]:
        return mm(self.across(m)), mm(self.down(n))


def flute_name(code: str | None) -> str | None:
    """골 코드(FB·B0·B·EB) → 계산에 쓰는 이름. F·G골은 E골로 본다 (box_cals 단가표와 같음)."""
    if not code:
        return None
    c = code.strip().upper()
    if len(c) == 2 and c[0] == "F":
        c = c[1]
    elif len(c) == 2 and c[1] == "0":
        c = c[0]
    return "E" if c in ("F", "G") else c


def blank(
    shape: str,
    length: Decimal | None,
    width: Decimal | None,
    height: Decimal | None,
    *,
    flute: str | None = None,
    both_sides: bool = False,
) -> Blank:
    """형태와 박스 규격 → 칼사이즈. flute가 없으면 원지만 쓰는 박스(마니라)."""
    if shape.startswith("PAD"):
        return _pad(length, width)
    if not length or not width or not height:
        raise CuttingError("박스 장·폭·고를 모두 넣어 주세요.")
    w, d, h = Decimal(length), Decimal(width), Decimal(height)
    if min(w, d, h) < MIN_DIM:
        raise CuttingError(f"박스 치수는 {MIN_DIM}mm 이상이어야 해요.")
    fl = flute_name(flute)
    board = fl is not None
    glue = piecewise(w + d, GLUE[board])
    if shape == "A":
        bw = 2 * w + 2 * d + glue
        bh = d + h + (A_OFFSET.get(fl or "", 0) if board else 0)
        return Blank(bw, bh, lambda m: m * bw + (m - 1) * GAP, lambda n: n * bh + (n - 1) * GAP)
    if shape.startswith("B_"):
        return _b(shape, w, d, h, board, glue)
    if shape == "G":
        return _g(w, d, h, fl, both_sides)
    raise CuttingError("이 박스 유형은 조·시트를 직접 넣어 주세요.")


def _pad(length: Decimal | None, width: Decimal | None) -> Blank:
    """패드: 접는 곳이 없어 장 × 폭이 그대로 칼사이즈다."""
    if not length or not width:
        raise CuttingError("패드의 장·폭을 넣어 주세요.")
    w, d = Decimal(length), Decimal(width)
    if min(w, d) < MIN_DIM:
        raise CuttingError(f"패드 치수는 {MIN_DIM}mm 이상이어야 해요.")
    return Blank(w, d, lambda m: m * w + (m - 1) * GAP, lambda n: n * d + (n - 1) * GAP)


def turned(b: Blank) -> Blank:
    """90도 돌려 앉힌 것."""
    return Blank(b.height, b.width, b.down, b.across)


def _alternate(first: Decimal, stagger: Decimal) -> Callable[[int], Decimal]:
    """세로로 앉힐 때 엇갈림·평행을 번갈아 더한다."""

    def down(n: int) -> Decimal:
        total = first
        for i in range(2, n + 1):
            total += stagger if i % 2 == 0 else GAP + first
        return total

    return down


def _b(shape: str, w: Decimal, d: Decimal, h: Decimal, board: bool, glue: Decimal) -> Blank:
    if shape == "B_THREE" and d < 35:
        raise CuttingError("삼면접착은 폭이 35mm 이상이어야 해요.")
    tuck = piecewise(w + d, TUCK[board])
    if tuck >= d:
        tuck = d - 2
    bw = 2 * w + 2 * d + glue
    if shape in ("B_CROSS", "B_FACE"):
        bh = h + 2 * d + 2 * tuck
        step = GAP + h + d + tuck + (d / 2 if shape == "B_FACE" else 0)
        return Blank(bw, bh, lambda m: m * bw, lambda n: bh + (n - 1) * step)
    flap = d / 2 + max(d / 5, Decimal(10))  # 바닥 긴 날개
    bh = h + d + tuck + flap
    return Blank(bw, bh, lambda m: m * bw, _alternate(bh, GAP + d / 2 + h + flap))


def _g(w: Decimal, d: Decimal, h: Decimal, fl: str | None, both_sides: bool) -> Blank:
    if h >= w or h >= d:
        raise CuttingError("G형은 고가 장·폭보다 작아야 해요.")
    key = "paper" if fl is None else "EB" if fl == "A" else fl
    if key == "E" and both_sides:
        key = "E2"
    if key not in G_SPEC:
        raise CuttingError(f"G형 {fl}골은 계산 규칙이 없어요. 조·시트를 직접 넣어 주세요.")
    t, double, gap = G_SPEC[key]
    bw = 2 * d + 3 * h
    bh = w + 4 * h + 2 * double + 2 * gap
    stagger = GAP + (h - t) + w + 2 * h + gap
    return Blank(bw, bh, lambda m: m * bw + (m - 1) * GAP, _alternate(bh, stagger))


# ---------------------------------------------------------------- 판형 · 시트 규격


@dataclass(frozen=True)
class SheetSpec:
    """시트를 정하는 사양."""

    paper: bool  # 원지를 쓰는가
    board: bool  # 원단을 쓰는가
    back_paper: bool = False  # 뒤 원지
    flute: str | None = None
    double_wall: bool = False  # 원단 양면 (지종배합 겹 수가 홀수)
    laminated: bool = False  # 라미네이팅 코팅
    printed: bool = False

    @property
    def heavy_print(self) -> bool:
        return self.paper and self.board and self.printed and flute_name(self.flute) in HEAVY_FLUTES


@dataclass(frozen=True)
class Candidate:
    cols: int
    rows: int
    blank_length: int
    blank_width: int
    press: str  # 인쇄기 dg / hl
    die_press: str  # 톰슨 dg / hl / out
    sheet: tuple[int, int] | None  # 원지 (원단만이면 원단)
    liner: tuple[int, int] | None  # 합지 원단
    back: tuple[int, int] | None  # 뒤 원지
    warnings: tuple[str, ...] = ()
    swap: bool = False  # 시트가 칼사이즈의 장·폭을 바꿔 앉은 방향인가

    @property
    def shown(self) -> tuple[int, int]:
        """시트(원지, 없으면 원단)와 같은 방향으로 적은 칼사이즈."""
        length, width = self.blank_length, self.blank_width
        return (width, length) if self.swap else (length, width)

    @property
    def up(self) -> int:
        return self.cols * self.rows


def die_press(length: int, width: int) -> str | None:
    """칼사이즈 → 톰슨 구분. 외주 한계도 넘으면 None."""
    return next((k for k in (DG, HL, OUT) if fits(length, width, DIE_LIMIT[k])), None)


def print_press(length: int, width: int, spec: SheetSpec) -> str:
    return HL if spec.heavy_print or not fits(length, width, DIE_LIMIT[DG]) else DG


def _allowance(c1: int, c2: int, press: str, *, merge: bool, laminated: bool) -> tuple[int, int]:
    dg = press == DG
    if merge:
        short_add, long_add = (15 if dg else 25), 10
    else:
        short_add = (25 if laminated else 20) if dg else (35 if laminated else 30)
        long_add = 20 if laminated else 10
    short, long = min(c1, c2) + short_add, max(c1, c2) + long_add
    if long <= short + 4:
        long = short + 5
    return (short, long) if c1 <= c2 else (long, short)


def _clamp_board(size: tuple[int, int], *, double_wall: bool, alone: bool) -> tuple[int, int]:
    length, width = max(size[0], 600 if double_wall else 430), max(size[1], 380)
    if alone and not ((length >= 450 and width >= 340) or (width >= 450 and length >= 340)):
        length = max(length, 450)
    return length, width


def _clamp_print(size: tuple[int, int], press: str) -> tuple[int, int]:
    long, short = PRINT_MIN[press]
    length, width = size
    if length <= width:
        return max(length, short), max(width, long)
    return max(length, long), max(width, short)


def sheet_sizes(
    blank_length: int, blank_width: int, press: str, spec: SheetSpec, *, swap: bool
) -> tuple[tuple[int, int], tuple[int, int] | None, tuple[int, int] | None]:
    """칼사이즈 → (시트, 합지 원단, 뒤 원지) 장×폭."""
    c1, c2 = (blank_width, blank_length) if swap else (blank_length, blank_width)
    if spec.board and not spec.paper:
        size = _allowance(c1, c2, press, merge=False, laminated=spec.laminated)
        return _clamp_board(size, double_wall=spec.double_wall, alone=True), None, None
    if not spec.board:
        size = _allowance(c1, c2, press, merge=False, laminated=spec.laminated)
        paper, liner = _clamp_print(size, press), None
    else:
        size = _allowance(c1, c2, press, merge=True, laminated=False)
        liner = _clamp_board(size, double_wall=spec.double_wall, alone=False)
        first = (liner[1] + 10, liner[0] + 10)  # 원지는 원단과 결이 직각
        paper = _clamp_print(first, HL if spec.heavy_print else press)
        if paper != first:
            liner = _clamp_board(
                (paper[1] - 10, paper[0] - 10), double_wall=spec.double_wall, alone=False
            )
    back = (paper[0] + 10, paper[1] + 10) if spec.back_paper else None
    return paper, liner, back


def swaps(shape: str, length: int, width: int, press: str, spec: SheetSpec) -> bool:
    """시트의 장·폭을 바꿔 앉히는가. 패드는 정한 결, 상관없으면 원단 폭이 덜 남는 쪽."""
    if shape in SWAP_GRAIN:
        return True
    if shape in ("PAD_L", "PAD_W"):  # 원지의 결은 시트의 장, 원단의 골은 시트의 폭 방향
        return (shape == "PAD_L") == spec.board
    if shape != "PAD" or not spec.board:
        return False

    def area(swap: bool) -> Decimal:
        sheet, liner, _back = sheet_sizes(length, width, press, spec, swap=swap)
        size = liner or sheet
        fit = board_fit(size[1], double=spec.double_wall)
        return Decimal(size[0] * fit.roll_width) / fit.lanes if fit else Decimal("Infinity")

    return area(True) < area(False)


def against_sheet(shape: str, length: int, width: int, press: str, spec: SheetSpec) -> bool:
    """계산한 칼사이즈의 장·폭이 시트와 반대 방향인가. 합지의 원지는 원단과 직각이다."""
    return swaps(shape, length, width, press, spec) != (spec.paper and spec.board)


def sheet_warnings(
    sheet: tuple[int, int] | None, press: str, spec: SheetSpec, colors: int = 0
) -> list[str]:
    """시트가 설비에 맞는지. 막지 않고 알린다."""
    out: list[str] = []
    if sheet is None:
        return out
    text = f"{sheet[0]}×{sheet[1]}"
    if spec.paper and spec.printed and press in PRINT_MAX and not fits(*sheet, PRINT_MAX[press]):
        lim = PRINT_MAX[press]
        out.append(f"{PRESS_LABEL[press]} 용지 초과: {text} (최대 {lim[0]}×{lim[1]})")
    if spec.paper and (spec.board or spec.back_paper) and not fits(*sheet, LAMINATE_MAX):
        out.append(f"합지 불가: 원지 {text} (최대 {LAMINATE_MAX[0]}×{LAMINATE_MAX[1]})")
    elif spec.paper and not spec.board and not fits(*sheet, PAPER_ONLY_MAX):
        out.append(f"톰슨 불가: 원지 {text} (최대 {PAPER_ONLY_MAX[0]}×{PAPER_ONLY_MAX[1]})")
    if press in MAX_COLORS and colors > MAX_COLORS[press]:
        out.append(f"{PRESS_LABEL[press]}은 최대 {MAX_COLORS[press]}도예요 (지금 {colors}도)")
    return out


def candidates(b: Blank, shape: str, spec: SheetSpec) -> list[Candidate]:
    """앉힐 수 있는 배치 모두 (외주 톰슨 한계 안)."""
    out: list[Candidate] = []
    for m in range(1, MAX_GRID + 1):
        for n in range(1, MAX_GRID + 1):
            bl, bw = b.grid(m, n)
            die = die_press(bl, bw)
            if die is None:
                break
            press = print_press(bl, bw, spec)
            sheet, liner, back = sheet_sizes(
                bl, bw, press, spec, swap=swaps(shape, bl, bw, press, spec)
            )
            warn = tuple(sheet_warnings(sheet, press, spec))
            turn = against_sheet(shape, bl, bw, press, spec)
            out.append(Candidate(m, n, bl, bw, press, die, sheet, liner, back, warn, turn))
    return out


# ---------------------------------------------------------------- 합판: 서로 다른 박스 둘


@dataclass(frozen=True)
class PairCandidate:
    """박스마다 직사각형 묶음을 만들어 옆이나 위아래로 붙인 배치 (견적용 추정값)."""

    grids: tuple[tuple[int, int], tuple[int, int]]  # 박스마다 가로 × 세로
    stacked: bool  # True = 위아래, False = 옆
    blank_length: int
    blank_width: int
    press: str
    die_press: str
    sheet: tuple[int, int]
    liner: tuple[int, int] | None
    back: tuple[int, int] | None
    warnings: tuple[str, ...] = ()
    swap: bool = False  # 시트가 칼사이즈의 장·폭을 바꿔 앉은 방향인가

    @property
    def shown(self) -> tuple[int, int]:
        """시트(원지, 없으면 원단)와 같은 방향으로 적은 칼사이즈."""
        length, width = self.blank_length, self.blank_width
        return (width, length) if self.swap else (length, width)

    @property
    def ups(self) -> tuple[int, int]:
        (a, b), (c, d) = self.grids
        return a * b, c * d


def same_grain(shape_a: str, shape_b: str) -> bool:
    if "PAD" in (shape_a[:3], shape_b[:3]):  # 패드는 상대에 맞춰 돌린다
        return True
    return (shape_a in SWAP_GRAIN) == (shape_b in SWAP_GRAIN)


def _blocks(b: Blank) -> list[tuple[int, int]]:
    span = range(1, MAX_GRID + 1)
    return [(m, n) for m in span for n in span if die_press(*b.grid(m, n))]


def pair_at(
    a: Blank,
    b: Blank,
    grids: tuple[tuple[int, int], tuple[int, int]],
    stacked: bool,
    shape: str,
    spec: SheetSpec,
) -> PairCandidate | None:
    """이 배치의 칼사이즈·시트. 외주 톰슨 한계를 넘으면 None."""
    (al, aw), (bl, bw) = a.grid(*grids[0]), b.grid(*grids[1])
    length = max(al, bl) if stacked else al + GAP + bl
    width = aw + GAP + bw if stacked else max(aw, bw)
    die = die_press(length, width)
    if die is None:
        return None
    press = print_press(length, width, spec)
    sheet, liner, back = sheet_sizes(
        length, width, press, spec, swap=swaps(shape, length, width, press, spec)
    )
    warn = tuple(sheet_warnings(sheet, press, spec))
    turn = against_sheet(shape, length, width, press, spec)
    return PairCandidate(grids, stacked, length, width, press, die, sheet, liner, back, warn, turn)


def pair_candidates(a: Blank, b: Blank, shape: str, spec: SheetSpec) -> list[PairCandidate]:
    """(첫 박스 조, 둘째 박스 조)마다 시트가 가장 작은 배치 하나. 두 박스는 결 방향이 같아야 한다.

    원본의 Y형 상짝·하짝 합판 규칙(5mm 띄워 옆 또는 위아래)을 서로 다른 박스로 넓혔다."""
    return [c[0] for c in pair_choices(a, b, shape, spec).values()]


def pair_choices(
    a: Blank, b: Blank, shape: str, spec: SheetSpec
) -> dict[tuple[int, int], tuple[PairCandidate, ...]]:
    """조 조합 → 톰슨 판형마다 시트가 가장 작은 배치. 시트가 작은 것부터."""
    best: dict[tuple[int, int], dict[str, tuple[tuple[int, int], PairCandidate]]] = {}
    second = _blocks(b)
    for ga in _blocks(a):
        for gb in second:
            for stacked in (False, True):
                c = pair_at(a, b, (ga, gb), stacked, shape, spec)
                if c is None:
                    continue
                rank = (c.sheet[0] * c.sheet[1], c.blank_length * c.blank_width)
                one = best.setdefault(c.ups, {})
                if c.die_press not in one or rank < one[c.die_press][0]:
                    one[c.die_press] = (rank, c)
    return {
        ups: tuple(c for _rank, c in sorted(one.values(), key=lambda x: x[0]))
        for ups, one in sorted(best.items())
    }


def flip[T: (Candidate, PairCandidate)](c: T, shape: str, spec: SheetSpec) -> T:
    """고른 칼사이즈의 장·폭을 서로 바꾼 것 (90도 돌려 앉힘). 종이의 결·골 방향도 따라 바뀐다."""
    length, width = c.blank_length, c.blank_width
    swap = not swaps(shape, length, width, c.press, spec)
    sheet, liner, back = sheet_sizes(length, width, c.press, spec, swap=swap)
    warn = tuple(sheet_warnings(sheet, c.press, spec))
    return replace(
        c,
        blank_length=width,
        blank_width=length,
        sheet=sheet,
        liner=liner,
        back=back,
        warnings=warn,
    )
