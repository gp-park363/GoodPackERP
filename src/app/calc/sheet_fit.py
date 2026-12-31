"""사는 종이 크기 (box_cals modules/paper, modules/corrugated).

- 원지: 필요한 시트가 들어가는 정규격(전지·2절·3절·4절·T3절) 중 가장 작은 것과
  변규격(필요 크기 + 여유)을 비교해 면적이 작은 쪽. 정규격에 안 들어가면 초과 할증.
- 원단: 폭을 공급사 원단 폭에 여러 줄(다폭)로 앉혀 1매에 드는 폭이 가장 작은 것.

매수는 정하지 않는다 (견적은 고객 요청 수량, 주문 단위로 올리지 않는다. 검토 문서 7.6).

box_cals calc/sheet_fit.py를 그대로 옮겼다 (12/31, 가이드 3.4). 연 단가 원지의 표준 단가가 쓰고,
나머지는 7단계의 새 견적부터 쓴다.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal


@dataclass(frozen=True)
class StockSize:
    """공급사가 파는 전지."""

    length: int  # 장 (결 방향)
    width: int
    no_flip: bool = False  # 결을 바꿔 쓸 수 없음
    ream_price: Decimal | None = None  # 이 크기의 연 단가 (연 단가 종이)


@dataclass(frozen=True)
class PaperFit:
    length: int
    width: int
    kind: str  # 전지·2절·… / 변규격 / 규격 초과
    ream_price: Decimal | None = None

    @property
    def area(self) -> Decimal:
        return Decimal(self.length * self.width) / 1_000_000

    @property
    def text(self) -> str:
        return f"{self.length}×{self.width} {self.kind}"


def _r(n: int, by: int) -> int:
    return int((Decimal(n) / by + Decimal("0.5")).to_integral_value(rounding=ROUND_FLOOR))


def _cuts(s: StockSize) -> list[tuple[int, int, bool, str]]:
    """전지 하나 → 자른 크기들 (장, 폭, 결 고정, 이름). 긴 변을 자른다."""
    long_l = s.length >= s.width

    def cut(by: int) -> tuple[int, int]:
        return (_r(s.length, by), s.width) if long_l else (s.length, _r(s.width, by))

    half_short = _r(min(s.length, s.width), 2)
    return [
        (s.length, s.width, s.no_flip, "전지"),
        (*cut(2), s.no_flip, "2절"),
        (*cut(3), s.no_flip, "3절"),
        (_r(s.length, 2), _r(s.width, 2), s.no_flip, "4절"),
        (max(s.length, s.width) - half_short, half_short, False, "T3절"),
    ]


def regular(
    length: int, width: int, stock: Sequence[StockSize], *, by_ream: bool
) -> PaperFit | None:
    """들어가는 정규격 중 면적이 가장 작은 것. 연 단가 종이는 전지만."""
    best: PaperFit | None = None
    for s in stock:
        pool = [(s.length, s.width, s.no_flip, "전지")] if by_ream else _cuts(s)
        for sl, sw, no_flip, kind in pool:
            for a, b in ((sl, sw),) if no_flip else ((sl, sw), (sw, sl)):
                if (
                    a >= length
                    and b >= width
                    and (best is None or a * b < best.length * best.width)
                ):
                    best = PaperFit(a, b, kind, s.ream_price)
    return best


def paper_fit(
    length: int,
    width: int,
    stock: Sequence[StockSize],
    *,
    variant_margin: int | None = None,
    oversize_rate: Decimal | None = None,
    by_ream: bool = False,
) -> PaperFit | None:
    """필요한 시트 → 사는 크기. 맞는 것이 없으면 None."""
    reg = regular(length, width, stock, by_ream=by_ream)
    if by_ream:
        return reg if reg and reg.ream_price is not None else None
    if reg is not None:
        if variant_margin is not None:
            v = PaperFit(length + variant_margin, width + variant_margin, "변규격")
            if v.area < reg.area:
                return v
        return reg
    if oversize_rate is None:
        return None
    f = 1 + oversize_rate
    up = [
        int((n * f + Decimal("0.5")).to_integral_value(rounding=ROUND_FLOOR))
        for n in (length, width)
    ]
    return PaperFit(up[0], up[1], "규격 초과")


@dataclass(frozen=True)
class BoardFit:
    roll_width: int  # 원단 폭
    lanes: int  # 다폭 수 (한 폭에서 나오는 시트 수)

    @property
    def text(self) -> str:
        return f"원단 폭 {self.roll_width} · {self.lanes}폭"


def is_double_wall(mix_name: str | None) -> bool:
    """지종배합 겹 수로 편면·양면: SK.K 2겹 = 편면, SK.K.K 3겹 = 양면."""
    return len([p for p in (mix_name or "").split(".") if p.strip()]) % 2 == 1


def _roll_widths(double: bool) -> list[int]:
    fine, coarse = (1800, 2100) if double else (1500, 1800)
    return sorted({*range(950, fine + 1, 50), *range(fine, coarse + 1, 100)})


def board_fit(width: int, *, double: bool) -> BoardFit | None:
    """원단 폭 고르기: 양옆 20mm + 줄 사이 5mm를 버린다. 최대 폭도 모자라면 None."""
    rolls = _roll_widths(double)
    best: tuple[Decimal, BoardFit] | None = None
    for k in range(1, 101):
        need = width * k + 20 + 5 * (k - 1)
        roll = next((w for w in rolls if w >= need), None)
        if roll is None:
            break
        score = Decimal(roll) / k
        if best is None or score < best[0]:
            best = (score, BoardFit(roll, k))
    return best[1] if best else None
