"""여분 매수 처음 값 (box_cals calc/spare.py에서 옮김, 12/31 가이드 7-2). 7-3의 새 견적부터 쓴다.

영업이 고칠 수 있는 처음 값이라 반올림까지 원본(JS)과 맞추려고 가중치는 float로 더한다.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from math import ceil, floor

from app.calc.process_price import Face

BUNDLE = 100  # 발주 단위를 모르는 원지의 묶음 매수
_BASE = (
    (4000, 1.5), (10000, 2), (15000, 3), (20000, 4), (30000, 5), (40000, 6), (50000, 7),
)  # fmt: skip
_GLUE = {"M1": 15, "M2": 30, "M3": 15, "M4": 40, "HAND": 40, "ETC": 20}


@dataclass(frozen=True)
class SpareWork:
    """여분을 정하는 작업 내용."""

    up: int  # 시트 한 장의 조 (합판은 더한 값)
    hardrong: bool = False  # 인쇄 판형
    die_hardrong: bool = False  # 톰슨 판형
    prints: Sequence[Face] = ()  # 하는 인쇄만
    foil: bool = False  # 박 또는 형압
    silk: bool = False
    windows: int = 0  # 창문라미 면 수
    lamination: bool = False
    handwork: bool = False
    thomson: bool = False
    glues: tuple[str, ...] = ()  # 접착 방식 (합판은 박스마다)


def _round(x: float) -> int:
    return floor(x + 0.5)  # JS Math.round


def _bundles(sheets: int) -> float:
    for under, n in _BASE:
        if sheets < under:
            return n
    return 8 if sheets <= 60000 else 8 + ceil((sheets - 60000) / 15000)


def paper_spare(sheets: int, w: SpareWork, unit: int | None = None) -> int:
    """원지 여분: 묶음 수 × 발주 단위."""
    if sheets <= 0:
        return 0
    base = _bundles(sheets) + (1 if w.hardrong else 0)

    def of(f: Face) -> float:
        special = f.spot + f.special
        return (base - 1 if special == 0 and f.colors <= 1 else base) + 0.5 * special

    if len(w.prints) > 1:
        n = (of(w.prints[0]) + of(w.prints[1])) * 0.75
    else:
        n = of(w.prints[0]) if w.prints else base - 1
    n += 0.5 if w.foil else 0
    n += 0.5 if w.silk else 0
    for _ in range(w.windows):
        n += 0.4
    n += 0.25 if w.lamination else 0
    n += 0.7 if w.handwork else 0
    n += 0.5 if {"M2", "M4"} & set(w.glues) else 0
    for up in (4, 8, 12):
        n += 0.25 if w.up >= up else 0
    return max(0, _round(n)) * (unit or BUNDLE)


def _step(sheets: int, base: int, step: int = 10) -> int:
    """2,000매를 넘으면 2,000매마다 step씩 더한다 (5매 단위)."""
    if sheets <= 2000:
        return base
    return _round((base + ((sheets - 2000) / 2000) * step) / 5) * 5


def board_spare(sheets: int, w: SpareWork) -> int:
    """원단 여분 매수."""
    if sheets <= 0:
        return 0
    n = ceil(sheets * 0.005) + 5 + (10 if w.lamination else 0)
    if w.thomson:
        base = 50 if w.up >= 12 else 35 if w.up >= 8 else 30 if w.up >= 4 else 20
        n += _step(sheets, base + (15 if w.die_hardrong else 0), 12 if w.die_hardrong else 10)
    if w.glues:
        n += _step(sheets, max(_GLUE.get(g, 0) for g in w.glues))
    return n


def round_up(sheets: int, unit: int | None) -> int:
    return -(-sheets // unit) * unit if unit and unit > 0 else sheets
