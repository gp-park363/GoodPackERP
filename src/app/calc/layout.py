"""합판 구성 면적·사용률·배부 비율 (설계서 6.1·6.2·6.4), 세트 UP 비율 검증 (6.2)."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal

from app.calc import ratio

MM2_PER_M2 = Decimal(1_000_000)


@dataclass(frozen=True)
class LayoutLine:
    item: str  # 품목 코드 또는 식별자 (계산에는 안 씀)
    up: int  # 1시트당 개수
    piece_area: Decimal  # 개체 전개 면적 (㎡, 품목 마스터)


@dataclass(frozen=True)
class LineResult:
    item: str
    up: int
    occupied_area: Decimal  # UP × 개체 전개 면적
    allocation_ratio: Decimal  # 점유 면적 ÷ 유효 면적


@dataclass(frozen=True)
class LayoutResult:
    sheet_area: Decimal  # 장 × 폭 (㎡)
    effective_area: Decimal  # Σ 점유 면적
    utilization: Decimal  # 유효 ÷ 시트
    total_up: int
    lines: list[LineResult]
    warnings: list[str] = field(default_factory=list)


def analyze(length_mm: int, width_mm: int, lines: Sequence[LayoutLine]) -> LayoutResult:
    if not lines:
        raise ValueError("합판 구성 상세가 없어요")
    if length_mm <= 0 or width_mm <= 0:
        raise ValueError("시트 장·폭은 0보다 커야 해요")
    for ln in lines:
        if ln.up <= 0 or ln.piece_area <= 0:
            raise ValueError(f"UP과 개체 면적은 0보다 커야 해요: {ln.item}")

    sheet_area = Decimal(length_mm) * Decimal(width_mm) / MM2_PER_M2
    occupied = [ln.piece_area * ln.up for ln in lines]
    effective = sum(occupied, Decimal(0))
    results = [
        LineResult(ln.item, ln.up, occ, ratio(occ / effective))
        for ln, occ in zip(lines, occupied, strict=True)
    ]
    utilization = ratio(effective / sheet_area)
    warnings = []
    if effective > sheet_area:
        warnings.append(
            f"유효 면적({effective}㎡)이 시트 면적({sheet_area}㎡)보다 커요. "
            "UP·개체 면적을 확인해 주세요."
        )
    return LayoutResult(
        sheet_area=sheet_area,
        effective_area=effective,
        utilization=utilization,
        total_up=sum(ln.up for ln in lines),
        lines=results,
        warnings=warnings,
    )


def check_set_ratio(parent_up: int, component_up: int, bom_qty: Decimal) -> str | None:
    """세트 합판: 구성품 UP이 '본체 UP × BOM 소요량'과 다르면 경고 문구 (설계서 6.2).

    예: 박스 2UP, BOM 속지 2EA → 속지는 4UP이어야 시트마다 세트가 맞는다.
    """
    expected = Decimal(parent_up) * bom_qty
    if Decimal(component_up) == expected:
        return None
    return (
        f"구성품 UP({component_up}UP)이 BOM 소요량과 맞지 않아요. "
        f"본체 {parent_up}UP × 소요량 {bom_qty:g} = {expected:g}UP이어야 해요."
    )
