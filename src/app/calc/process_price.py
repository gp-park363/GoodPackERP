"""공정 금액 (12/31, box_cals 가이드 3단계). 견적·외주 발주·정산·사내 원가가 함께 쓰는 함수 하나.
지금 견적 화면은 calc/quote.py를 쓰고 7-3에서 이 함수로 바꾼다 (box_cals에서 옮김).

    금액 = MAX(기본비 + 단가 × 과금 수량, 장당 최저 × 매수, 최소) + 세팅비 + 별색비

- 새 칸(구간·장당 최저·세팅비·별색비)이 비어 있으면 예전 식 MAX(기본비 + 단가 × 수량, 최소)와 같다.
- 단가 구간은 매수·연수·시트 면적 중 하나로 고른다. 계단식이거나 사이를 직선으로 잇는다.
- 과금 수량: 매 · EA · 판 · ㎡ · 매×도수(SHTC) · 매×환산도수(SHTE) · 연×환산도수(REAMC)
- 앞·뒤 인쇄는 면마다 따로 계산해 더한다.
- 양면합지는 1차 + 2차(할증), 최소 금액은 1차 + 2차 + 추가 공임.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction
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
    area: Decimal | None = None  # 이 면 시트 면적 ㎡ (비우면 앞 시트)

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
    face: int | None = None  # 인쇄 앞(0)·뒤(1)를 다른 공정 줄로 계산할 때 그 면만
    back: bool = False  # 뒤 원지에 하는 공정
    second: Rate | None = None  # 양면합지 2차
    second_rate: Decimal = Decimal(1)  # 2차 할증
    second_setup: Decimal = ZERO  # 2차 최소 금액에 더하는 공임
    # 최소 금액을 별색 단독(원색 0) 별색 수마다 바꾼다: {3: 250000, …}
    spot_only_min: Mapping[int, Decimal] = field(default_factory=dict)


@dataclass(frozen=True)
class Work:
    """작업량: 견적은 요청 수량, 외주 정산은 확인 수량, 사내 원가는 실적 투입 수량."""

    sheets: int
    qty: int
    area: Decimal = ZERO  # 시트 면적 ㎡
    plates: int = 0
    colors: int = 0
    press: str = DG
    faces: Sequence[Face] = ()
    back_area: Decimal | None = None  # 뒤 원지 면적 ㎡


@dataclass(frozen=True)
class Charge:
    amount: Decimal  # 반올림 전
    qty: Decimal  # 과금 수량
    unit_price: Decimal  # 적용 단가
    at_min: bool = False  # 최소 금액을 적용했나
    note: str = ""  # 계산 근거


UNIT_TEXT: dict[Basis, str] = {
    "sheet": "매",
    "ea": "개",
    "plate": "판",
    "m2": "㎡",
    "sheet_color": "매×도",
}


def parse_spot_only(text: str | None) -> dict[int, Decimal]:
    """'3:250000,4:400000' → {3: 250000, 4: 400000}."""
    pairs = (t.split(":") for t in (text or "").split(",") if ":" in t)
    return {int(k): Decimal(v.strip()) for k, v in pairs}


def parse_ratio(text: str) -> Decimal:
    """'135/99' 같은 설정값 → Decimal."""
    try:
        f = Fraction(text.replace(" ", ""))
    except (ValueError, ZeroDivisionError) as e:
        raise ValueError(f"135/99나 1.36처럼 넣어 주세요: {text}") from e
    return Decimal(f.numerator) / Decimal(f.denominator)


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


def standard_unit(p: Rate, sheets: int, area: Decimal, press: str) -> Decimal:
    """이 매수의 기준 단가 (담당자가 넣은 단가는 보지 않는다). 화면에 보일 때 쓴다."""
    return pick_tier(p, _tier_at(p, sheets, area, press))[0]


def _reams(p: Rate, sheets: int, area: Decimal, press: str) -> Decimal:
    reams = Decimal(sheets) / sheets_per_ream(press, area)
    return Decimal(ceil_int(reams)) if p.tier_basis == "ream" and not p.tier_linear else reams


def _tier_at(p: Rate, sheets: int, area: Decimal, press: str) -> Decimal:
    """단가 구간을 고르는 값."""
    match p.tier_basis:
        case "sheet":
            return Decimal(sheets)
        case "ream":
            return _reams(p, sheets, area, press)
        case "area":
            return area


def _n(x: Decimal, places: int = 2) -> str:
    s = f"{x:,.{places}f}"
    return s.rstrip("0").rstrip(".") if "." in s else s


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
    area = (face.area if face else None) or (w.back_area if p.back else None) or w.area
    if p.basis in ("sheet_equiv", "ream_equiv"):
        eq = p.equiv_colors
        if eq is None:
            f = face or Face()
            eq = equiv_colors(f.colors, f.spot, f.special, w.press)
        by_sheet = p.basis == "sheet_equiv"
        many = Decimal(w.sheets) if by_sheet else _reams(p, w.sheets, area, w.press)
        n = many * eq
        text = f"{eq}도 × {_n(many, 3)}{'매' if by_sheet else '연'}"
    else:
        one = replace(w, area=area, colors=face.total if face else w.colors)
        n = basis_qty(p.basis, one)
        text = f"{_n(n)}{UNIT_TEXT[p.basis]}"
    unit, floor = pick_tier(p, _tier_at(p, w.sheets, area, w.press))
    if p.fixed_price is not None:
        unit = p.fixed_price
    raw = p.base_fee + unit * n
    note = f"{_n(unit)}원 × {text}"
    if p.base_fee:
        note = f"{_n(p.base_fee)} + {note}"
    if floor and floor * w.sheets > raw:
        raw = floor * w.sheets
        note = f"장당 최저 {_n(floor)}원 × {w.sheets:,}매"
    low = p.min_charge
    if face and not face.colors and not face.special and face.spot in p.spot_only_min:
        low = p.spot_only_min[face.spot]
    if low > raw:
        note += f" = {_n(raw, 0)} → 최소 {_n(low, 0)}"
    return Charge(max(raw, low), n, unit, low > raw, note)


def charge(p: Rate, w: Work) -> Charge:
    """공정 금액과 계산 근거."""
    if p.second is not None:
        return _double(p, p.second, w)
    if p.face is not None:
        w = replace(w, faces=w.faces[p.face : p.face + 1])
    faces: list[Face | None] = [f for f in w.faces if f.total] if p.per_face else []
    parts = [_core(p, w, f) for f in faces or [None]]
    names = ("앞 ", "뒤 ") if len(parts) > 1 else ("",)
    note = " / ".join(n + c.note for n, c in zip(names, parts, strict=False))
    amount = sum((c.amount for c in parts), ZERO) + p.setup_fee
    if p.setup_fee:
        note += f" + 세팅 {_n(p.setup_fee, 0)}"
    ink = sum((f.spot * p.spot_fee + f.special * p.special_fee for f in w.faces), ZERO)
    if ink:
        note += f" + 별색 {_n(ink, 0)}"
    return Charge(
        amount + ink,
        sum((c.qty for c in parts), ZERO),
        parts[0].unit_price,
        any(c.at_min for c in parts),
        note,
    )


def _double(p: Rate, second: Rate, w: Work) -> Charge:
    """양면합지: 작업비 1차 + 2차(할증)와 공임 1차 + 2차 + 추가 중 큰 것."""
    one = _core(replace(p, min_charge=ZERO, second=None), w, None)
    two = _core(replace(second, min_charge=ZERO, back=True), w, None)
    work = one.amount + two.amount * p.second_rate
    low = p.min_charge + second.min_charge + p.second_setup
    note = f"1차 {one.note} + 2차 {two.note} (할증 {_n(p.second_rate, 3)})"
    if low > work:
        note += f" = {_n(work, 0)} → 최소 {_n(low, 0)}"
    return Charge(max(work, low), one.qty + two.qty, one.unit_price, low > work, note)


def won(x: Decimal) -> Decimal:
    return x.quantize(Decimal(1), rounding=ROUND_HALF_UP)
