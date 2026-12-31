"""판형 (box_cals 기준정보 가이드 2.2, 12/31): 대국전(dg) · 하드롱(hl).

- 칼사이즈가 대국전 톰슨 한계(1020×720) 안이면 대국전, 넘으면 하드롱.
- 칼사이즈가 아직 없으면 시트 규격을 대국전 인쇄 용지 한계(1040×740)와 비교한다.
- 인쇄한 원지를 A·EB·BB·BA골에 합지하면 크기와 상관없이 하드롱. UV는 대국전.
기준 크기는 box_cals 값 (생산 확인 전, 가이드 6장).
"""

from decimal import Decimal

DG, HL = "dg", "hl"
DIE_MAX_DG = (1020, 720)
PRINT_MAX_DG = (1040, 740)
DIE_MAX_HL = (1270, 910)  # 넘으면 톰슨 「한계 초과」 (out)
HEAVY_FLUTES = ("A", "EB", "BB", "BA")

type Size = tuple[Decimal | int | None, Decimal | int | None]


def _fits(size: tuple[Decimal | int, Decimal | int], limit: tuple[int, int]) -> bool:
    return max(size) <= limit[0] and min(size) <= limit[1]


def _known(size: Size) -> tuple[Decimal | int, Decimal | int] | None:
    a, b = size
    return (a, b) if a and b else None


def press_for(blank: Size, sheet: Size, *, liner_flute: str | None = None, uv: bool = False) -> str:
    """판형. liner_flute = 원지에 합지하는 원단의 골 (코드 'A0'·'EB')."""
    if uv:
        return DG
    if (liner_flute or "").upper().rstrip("0") in HEAVY_FLUTES:
        return HL
    if (b := _known(blank)) is not None:
        return DG if _fits(b, DIE_MAX_DG) else HL
    if (s := _known(sheet)) is not None:
        return DG if _fits(s, PRINT_MAX_DG) else HL
    return DG


def die_press(blank: Size, sheet: Size) -> str:
    """톰슨 판형: 대국전 / 하드롱 / 한계 초과(out). 칼사이즈가 없으면 시트 규격으로 본다."""
    size = _known(blank) or _known(sheet)
    if size is None or _fits(size, DIE_MAX_DG):
        return DG
    return HL if _fits(size, DIE_MAX_HL) else "out"
