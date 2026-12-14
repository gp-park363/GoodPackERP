"""합판 구성 사용률·배부 비율 (설계서 6.1·6.2, 변경 검토 2.6), 세트 조 비율 검증 (6.2).

배부 (12/11): 다른 품목을 함께 앉힐 때만 **조 수 비율**로 나눈다. 같은 판에 앉힌 부속품
(본체의 구성품)은 조 수를 세지 않고 0, 그 몫은 본체에 들어간다.
비교 (12/14): 단 면적 (장 + 폭) × 2 × 고 × 조 비율로 배부했다면 얼마인지 함께 낸다.
사용률: 칼사이즈(장 × 폭) × 조 ÷ 시트 면적. 칼사이즈가 없는 품목이 있으면 계산하지 않는다.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal

from app.calc import ratio

MM2_PER_M2 = Decimal(1_000_000)


def side_area(
    length: Decimal | int | None, width: Decimal | int | None, height: Decimal | int | None
) -> Decimal | None:
    """단 면적 (㎡) = (장 + 폭) × 2 × 고 (박스 규격 mm). 고가 없으면 None (패딩 등 평판)."""
    if not length or not width or not height:
        return None
    return Decimal(length + width) * 2 * Decimal(height) / MM2_PER_M2


@dataclass(frozen=True)
class LayoutLine:
    item: str  # 품목 코드 또는 식별자 (계산에는 안 씀)
    up: int  # 조 (1시트당 개수)
    piece_area: Decimal | None = None  # 칼사이즈 면적 (㎡). 사용률 참고
    side_area: Decimal | None = None  # 단 면적 (㎡). 배부 비교
    component: bool = False  # 같은 판에 앉힌 부속품 (본체가 이 판에 있음)


@dataclass(frozen=True)
class LineResult:
    item: str
    up: int
    occupied_area: Decimal | None  # 조 × 칼사이즈 면적
    allocation_ratio: Decimal  # 조 수 기준 (부속품 0)
    compare_ratio: Decimal | None  # 단 면적 × 조 기준 (비교할 수 없으면 None)


@dataclass(frozen=True)
class LayoutResult:
    sheet_area: Decimal  # 장 × 폭 (㎡)
    effective_area: Decimal | None  # Σ 조 × 칼사이즈 면적
    utilization: Decimal | None  # 유효 ÷ 시트
    total_up: int
    lines: list[LineResult]
    warnings: list[str] = field(default_factory=list)


def _ratios(weights: list[Decimal]) -> list[Decimal]:
    total = sum(weights, Decimal(0))
    return [ratio(w / total) for w in weights]


def analyze(length_mm: int, width_mm: int, lines: Sequence[LayoutLine]) -> LayoutResult:
    if not lines:
        raise ValueError("합판 구성 상세가 없어요")
    if length_mm <= 0 or width_mm <= 0:
        raise ValueError("시트 장·폭은 0보다 커야 해요")
    for ln in lines:
        if ln.up <= 0:
            raise ValueError(f"조는 1 이상이어야 해요: {ln.item}")

    sheet_area = Decimal(length_mm) * Decimal(width_mm) / MM2_PER_M2
    # 본체 = 부속품이 아닌 줄. 모두 부속품이면(본체 없는 판) 모두 본체로 본다
    main = [not ln.component for ln in lines]
    if not any(main):
        main = [True] * len(lines)
    alloc = _ratios(
        [Decimal(ln.up) if m else Decimal(0) for ln, m in zip(lines, main, strict=True)]
    )
    compare: list[Decimal | None] = [None] * len(lines)
    mains = [ln for ln, m in zip(lines, main, strict=True) if m]
    if len(mains) > 1 and all(ln.side_area for ln in mains):
        compare = list(
            _ratios(
                [
                    (ln.side_area or Decimal(0)) * ln.up if m else Decimal(0)
                    for ln, m in zip(lines, main, strict=True)
                ]
            )
        )
    occupied = [ln.piece_area * ln.up if ln.piece_area else None for ln in lines]
    effective = (
        sum((o for o in occupied if o is not None), Decimal(0))
        if all(o is not None for o in occupied)
        else None
    )
    results = [
        LineResult(ln.item, ln.up, occ, a, c)
        for ln, occ, a, c in zip(lines, occupied, alloc, compare, strict=True)
    ]
    warnings = []
    if effective is not None and effective > sheet_area:
        warnings.append(
            f"칼사이즈 합({effective}㎡)이 시트 면적({sheet_area}㎡)보다 커요. "
            "조·칼사이즈를 확인해 주세요."
        )
    return LayoutResult(
        sheet_area=sheet_area,
        effective_area=effective,
        utilization=ratio(effective / sheet_area) if effective is not None else None,
        total_up=sum(ln.up for ln in lines),
        lines=results,
        warnings=warnings,
    )


def check_set_ratio(parent_up: int, component_up: int, bom_qty: Decimal) -> str | None:
    """세트 합판: 구성품 조가 '본체 조 × 구성품 개수'와 다르면 경고 문구 (설계서 6.2).

    예: 박스 2조, 구성품 속지 2EA → 속지는 4조여야 시트마다 세트가 맞는다.
    """
    expected = Decimal(parent_up) * bom_qty
    if Decimal(component_up) == expected:
        return None
    return (
        f"구성품 조({component_up}조)가 구성품 개수와 맞지 않아요. "
        f"본체 {parent_up}조 × 소요량 {bom_qty:g} = {expected:g}조여야 해요."
    )
