"""견적 산출 (설계서 13.2).

    시트 수   = 올림(수량 ÷ 조 ÷ 누적 수율) + 여분 시트
    자재비    = 시트 수 × (원지 단가 + 합지 원단 단가) × 배부 비율   ※ 원단도 원지처럼 면적 배부
    판비      = 판 수 × 판 단가 × 배부 비율                     ※ 고정비 (오프셋)
    공정비    = Σ (가공비 + 원료비) × (Split 전 공정이면 배부 비율)
      가공비  = MAX(기본비 + 단위단가 × 과금 수량, 최소정산)
      원료비  = 원료비 단가 × 원료 기준 수량 (v1.4 3.4: 잉크·접착제 등은 재고 대신 원료비)
      과금·원료 기준 수량: 매 = 시트 수, 매×도수 = 시트 수 × 도수, ㎡ = 시트 수 × 시트 면적,
                         판 = 판 수, EA = 수량
    구성비    = 개당 구성품·부속품 원가 × 수량
    제조원가  = 자재비 + 판비 + 공정비 + 구성비 (+ 단가 포함 준비 비용)
    견적단가  = 올림(제조원가 ÷ 수량 × (1 + 목표 마진율))        → 원 단위
    견적금액  = 견적단가 × 수량

금액 반올림: 항목별 원 단위 반올림(HALF_UP), 단가는 원 단위 올림 (손해 보지 않는 쪽).
반올림 기준이 바뀌면 여기만 고친다 (실제 견적 3~5건 검산 후 확정, 진행 계획 6.1).
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from app.calc import ceil_int
from app.calc.job import required_sheets

Basis = Literal["sheet", "ea", "plate", "sheet_color", "m2"]
# 공정단가표 과금 단위 → 기준
UNIT_BASIS: dict[str, Basis] = {
    "SHT": "sheet",
    "PLATE": "plate",
    "EA": "ea",
    "SHTC": "sheet_color",
    "M2": "m2",
}


def won(x: Decimal) -> Decimal:
    return x.quantize(Decimal(1), rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class ProcessCost:
    """공정단가표 한 줄을 견적에 쓰는 형태로."""

    label: str
    base_fee: Decimal
    unit_price: Decimal
    min_charge: Decimal
    basis: Basis  # 과금 수량: 시트(SHT) / 개(EA) / 판(PLATE) / 매×도수(SHTC) / ㎡(M2)
    pre_split: bool  # Split 전 공정 → 판 구성 배부 비율을 곱한다
    material_price: Decimal = Decimal(0)  # 원료비 단가
    material_basis: Basis | None = None


@dataclass(frozen=True)
class QuoteInput:
    qty: int
    up: int
    yield_: Decimal  # 누적 수율 (Split 전 시트 공정 로스)
    spare_sheets: int
    sheet_price: Decimal  # 시트 1매 단가 (원지: 연 단가 ÷ 500, 원단: 매·㎡ 환산)
    liner_price: Decimal = Decimal(0)  # 합지 원단 1매 단가 (합지 공정이 있을 때)
    allocation_ratio: Decimal = Decimal(1)  # 판 구성 시 이 품목의 배부 비율
    plates: int = 0
    plate_price: Decimal = Decimal(0)  # 판재 + 소부
    processes: Sequence[ProcessCost] = ()
    component_unit_cost: Decimal = Decimal(0)  # 속지·부속품 개당 원가 합
    prep_cost_included: Decimal = Decimal(0)  # 단가에 포함하는 준비 비용 (미결 20)
    freight: Decimal = Decimal(0)  # 운송비 (수량 구간마다 한 번, 배부 비율로 나눈 몫, 12/30)
    margin_rate: Decimal = Decimal(0)
    colors: int = 0  # 인쇄 도수 합 (앞·뒤 도수 + 별색)
    sheet_area: Decimal = Decimal(0)  # 시트 1매 면적 ㎡


@dataclass(frozen=True)
class ProcessLine:
    label: str
    qty: Decimal  # 과금 수량
    amount: Decimal  # 가공비 + 원료비
    material: Decimal = Decimal(0)  # 그중 원료비
    material_qty: Decimal = Decimal(0)


@dataclass(frozen=True)
class QuoteResult:
    qty: int
    sheets: int
    material: Decimal
    plate: Decimal
    process: Decimal
    raw_material: Decimal  # 공정비 중 원료비
    component: Decimal
    prep: Decimal
    cost: Decimal  # 제조원가
    unit_cost: Decimal  # 개당 원가 (소수 둘째 자리)
    unit_price: Decimal  # 견적단가 (원)
    amount: Decimal  # 견적금액
    process_lines: list[ProcessLine]
    freight: Decimal = Decimal(0)  # 운송비


def process_amount(p: ProcessCost, qty: Decimal | int) -> Decimal:
    return max(p.base_fee + p.unit_price * qty, p.min_charge)


def basis_qty(
    basis: Basis, *, sheets: int, qty: int, plates: int, colors: int, sheet_area: Decimal
) -> Decimal:
    """기준별 수량. 실제 원가(실적 수량)도 같은 함수를 쓴다."""
    match basis:
        case "sheet":
            return Decimal(sheets)
        case "ea":
            return Decimal(qty)
        case "plate":
            return Decimal(plates)
        case "sheet_color":
            return Decimal(sheets * colors)
        case "m2":
            return Decimal(sheets) * sheet_area


def estimate(q: QuoteInput) -> QuoteResult:
    if q.qty <= 0:
        raise ValueError("수량은 0보다 커야 해요")
    # 0은 부속품 (12/15, 3.9 R2): 시트·판·Split 전 공정은 본체가 지고, 그 뒤 공정만 이 줄에
    if not (Decimal(0) <= q.allocation_ratio <= Decimal(1)):
        raise ValueError("배부 비율은 0 이상 1 이하여야 해요")
    sheets = required_sheets(q.qty, q.up, q.yield_) + q.spare_sheets
    ratio = q.allocation_ratio
    material = won(sheets * (q.sheet_price + q.liner_price) * ratio)
    plate = won(q.plates * q.plate_price * ratio)
    lines: list[ProcessLine] = []

    def n(b: Basis) -> Decimal:
        return basis_qty(
            b,
            sheets=sheets,
            qty=q.qty,
            plates=q.plates,
            colors=q.colors,
            sheet_area=q.sheet_area,
        )

    for p in q.processes:
        share = ratio if p.pre_split else Decimal(1)
        cnt = n(p.basis)
        mq = n(p.material_basis) if p.material_basis and p.material_price else Decimal(0)
        mat = won(p.material_price * mq * share)
        amt = won(process_amount(p, cnt) * share) + mat
        lines.append(ProcessLine(p.label, cnt, amt, mat, mq))
    process = sum((ln.amount for ln in lines), Decimal(0))
    raw_material = sum((ln.material for ln in lines), Decimal(0))
    component = won(q.component_unit_cost * q.qty)
    prep = won(q.prep_cost_included)
    freight = won(q.freight)
    cost = material + plate + process + component + prep + freight
    unit_cost = (cost / q.qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    unit_price = Decimal(ceil_int(cost / q.qty * (1 + q.margin_rate)))
    return QuoteResult(
        qty=q.qty,
        sheets=sheets,
        material=material,
        plate=plate,
        process=process,
        raw_material=raw_material,
        component=component,
        prep=prep,
        cost=cost,
        unit_cost=unit_cost,
        unit_price=unit_price,
        amount=unit_price * q.qty,
        process_lines=lines,
        freight=freight,
    )


_THOUSANDS = re.compile(r"^\d{1,3}(,\d{3})+$")


def parse_tiers(text: str) -> list[int]:
    """'1,000 / 3,000 / 5,000' 또는 '1000,3000,5000' → [1000, 3000, 5000] (중복 제거, 오름차순).

    공백·/·; 로 나눈 조각이 '1,000'처럼 천 단위 쉼표 모양이면 한 수로, 아니면 쉼표로 다시 나눈다.
    """
    out: set[int] = set()
    for token in re.split(r"[\s/;]+", text.strip()):
        token = token.strip(",")  # '1,000, 3,000'의 '1,000,' (12/15)
        parts = [token] if _THOUSANDS.match(token) else token.split(",")
        for part in parts:
            part = part.replace(",", "").strip()
            if not part:
                continue
            if not part.isdigit() or int(part) <= 0:
                raise ValueError(f"수량 구간은 0보다 큰 정수여야 해요: {part}")
            out.add(int(part))
    if not out:
        raise ValueError("수량 구간을 하나 이상 넣어 주세요")
    return sorted(out)
