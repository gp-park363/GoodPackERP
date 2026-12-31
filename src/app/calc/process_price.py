"""공정 금액 (12/31, box_cals 가이드 3단계). 외주 발주·정산·사내 원가가 함께 쓰는 함수 하나.
견적은 7단계에서 이 함수로 바꾼다 (box_cals calc/process_price.py에서 옮김).

    금액 = MAX(기본비 + 단가 × 과금 수량, 장당 최저 × 매수, 최소) + 세팅비 + 별색비

- 새 칸(구간·장당 최저·세팅비·별색비)이 비어 있으면 예전 식 MAX(기본비 + 단가 × 수량, 최소)와 같다.
- 단가 구간은 매수·연수·시트 면적 중 하나로 고른다. 계단식이거나 사이를 직선으로 잇는다.
- 과금 수량: 매 · EA · 판 · ㎡ · 매×도수(SHTC) · 매×환산도수(SHTE) · 연×환산도수(REAMC)
- 앞·뒤 인쇄는 면마다 따로 계산해 더한다.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from app.calc import ceil_int
from app.calc.plate import DG

Basis = Literal["sheet", "ea", "plate", "sheet_color", "m2", "sheet_equiv", "ream_equiv"]
TierBasis = Literal["sheet", "ream", "area"]
# 공정단가표 과금 단위 → 기준. 없는 단위를 개당으로 넘기지 않는다 (가이드 3.3)
UNIT_BASIS: dict[str, Basis] = {
    "SHT": "sheet",
    "PLATE": "plate",
    "EA": "ea",
    "SHTC": "sheet_color",
    "M2": "m2",
    "SHTE": "sheet_equiv",
    "REAMC": "ream_equiv",
}
ZERO = Decimal(0)
SMALL_SHEET_M2 = Decimal("0.43")  # 대국전에서 이보다 작은 시트는 1연 = 1,000매


@dataclass(frozen=True)
class Face:
    """인쇄 한 면."""

    colors: int = 0
    spot: int = 0  # 별색
    special: int = 0  # 특별색 (금·은 등)

    @property
    def total(self) -> int:
        return self.colors + self.spot + self.special


@dataclass(frozen=True)
class Tier:
    start: Decimal  # 기준 수량 이상
    unit_price: Decimal
    min_unit: Decimal | None = None  # 이 구간의 장당 최저


@dataclass(frozen=True)
class Rate:
    """공정단가표 한 줄을 계산에 쓰는 형태로."""

    basis: Basis
    unit_price: Decimal
    base_fee: Decimal = ZERO
    min_charge: Decimal = ZERO
    min_unit: Decimal | None = None  # 장당 최저
    setup_fee: Decimal = ZERO  # 최소 금액과 따로 더하는 세팅비
    spot_fee: Decimal = ZERO  # 별색 1도마다 (수지인쇄 잉크)
    special_fee: Decimal = ZERO  # 특별색 1도마다
    tiers: tuple[Tier, ...] = ()
    tier_basis: TierBasis = "sheet"
    tier_linear: bool = False  # True면 구간 사이를 직선으로. False인 연수는 올림한 연수로 센다
    equiv_colors: int | None = None  # 환산도수 고정 (기계코팅 2도·4도)
    fixed_price: Decimal | None = None  # 담당자가 넣은 단가 (구간·표준 단가 대신)
    per_face: bool = False  # 인쇄: 면마다 계산
    # 최소 금액을 별색 단독(원색 0) 별색 수마다 바꾼다: {3: 250000, …}
    spot_only_min: Mapping[int, Decimal] = field(default_factory=dict)


@dataclass(frozen=True)
class Work:
    """작업량: 외주 정산은 확인 수량, 사내 원가는 실적 투입 수량."""

    sheets: int
    qty: int
    area: Decimal = ZERO  # 시트 면적 ㎡
    plates: int = 0
    colors: int = 0
    press: str = DG
    faces: Sequence[Face] = ()


@dataclass(frozen=True)
class Charge:
    amount: Decimal  # 반올림 전
    qty: Decimal  # 과금 수량
    unit_price: Decimal  # 적용 단가
    at_min: bool = False  # 최소 금액을 적용했나


def parse_spot_only(text: str | None) -> dict[int, Decimal]:
    """'3:250000,4:400000' → {3: 250000, 4: 400000}."""
    pairs = (t.split(":") for t in (text or "").split(",") if ":" in t)
    return {int(k): Decimal(v.strip()) for k, v in pairs}


def equiv_colors(colors: int, spot: int, special: int, press: str) -> int:
    """환산도수: 별색·특별색에 가중치 (box_cals modules/print)."""
    if colors >= 1:
        if (spot, special) in ((1, 0), (0, 1)) and colors <= 4:
            return (4 if colors == 1 else 6) + special
        return colors + spot * 2 + special * 3
    if press == DG:
        return spot * 3 + special * 4
    if special:
        return 4 + (special - 1) * 4 + spot * 3
    return 4 + (spot - 1) * 3 if spot else 0


def sheets_per_ream(press: str, area: Decimal) -> int:
    return 1000 if press == DG and area and area < SMALL_SHEET_M2 else 500


def pick_tier(p: Rate, x: Decimal) -> tuple[Decimal, Decimal | None]:
    """구간 단가와 장당 최저. 구간이 없으면 표준 단가."""
    if not p.tiers:
        return p.unit_price, p.min_unit
    tiers = sorted(p.tiers, key=lambda t: t.start)
    now = tiers[0]
    for t in tiers:
        if x >= t.start:
            now = t
    floor = now.min_unit if now.min_unit is not None else p.min_unit
    nxt = next((t for t in tiers if t.start > x), None)
    if not p.tier_linear or nxt is None or x <= now.start:
        return now.unit_price, floor
    ratio = (x - now.start) / (nxt.start - now.start)
    return now.unit_price + (nxt.unit_price - now.unit_price) * ratio, floor


def basis_qty(basis: Basis, w: Work) -> Decimal:
    """과금·원료 기준 수량 (환산도수 단위는 면마다 달라 charge에서 센다)."""
    match basis:
        case "sheet":
            return Decimal(w.sheets)
        case "ea":
            return Decimal(w.qty)
        case "plate":
            return Decimal(w.plates)
        case "sheet_color":
            return Decimal(w.sheets * w.colors)
        case "m2":
            return Decimal(w.sheets) * w.area
        case _:
            raise ValueError(f"면마다 계산하는 단위예요: {basis}")


def _core(p: Rate, w: Work, face: Face | None) -> Charge:
    """세팅비를 빼고 MAX까지 (한 면)."""
    reams = Decimal(w.sheets) / sheets_per_ream(w.press, w.area)
    if p.tier_basis == "ream" and not p.tier_linear:
        reams = Decimal(ceil_int(reams))
    if p.basis in ("sheet_equiv", "ream_equiv"):
        eq = p.equiv_colors
        if eq is None:
            f = face or Face()
            eq = equiv_colors(f.colors, f.spot, f.special, w.press)
        n = (Decimal(w.sheets) if p.basis == "sheet_equiv" else reams) * eq
    elif p.basis == "sheet_color" and face is not None:
        n = Decimal(w.sheets * face.total)
    else:
        n = basis_qty(p.basis, w)
    unit, floor = pick_tier(
        p, {"sheet": Decimal(w.sheets), "ream": reams, "area": w.area}[p.tier_basis]
    )
    if p.fixed_price is not None:
        unit = p.fixed_price
    raw = p.base_fee + unit * n
    if floor:
        raw = max(raw, floor * w.sheets)
    low = p.min_charge
    if face and not face.colors and not face.special and face.spot in p.spot_only_min:
        low = p.spot_only_min[face.spot]
    return Charge(max(raw, low), n, unit, low > raw)


def charge(p: Rate, w: Work) -> Charge:
    """공정 금액."""
    faces: list[Face | None] = [f for f in w.faces if f.total] if p.per_face else []
    parts = [_core(p, w, f) for f in faces or [None]]
    amount = sum((c.amount for c in parts), ZERO) + p.setup_fee
    amount += sum((f.spot * p.spot_fee + f.special * p.special_fee for f in w.faces), ZERO)
    return Charge(
        amount,
        sum((c.qty for c in parts), ZERO),
        parts[0].unit_price,
        any(c.at_min for c in parts),
    )


def won(x: Decimal) -> Decimal:
    return x.quantize(Decimal(1), rounding=ROUND_HALF_UP)
