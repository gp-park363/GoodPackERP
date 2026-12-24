"""준비비 (12/24): 디자인비·목형비·박·수지판비를 견적에서 한 번 정한다.

- 금액과 청구 방식(별도 청구·단가 포함·무상)은 영업이 정한다. 견적 → 수주로 그대로 넘어간다.
- 기본값 = 준비비 기준 단가(영업, PrepRate). 이미 쓸 수 있는 디자인·목형·판이 있으면 0원,
  기준 단가가 없어도 0원. 목형비·박·수지판비는 판에 하나라 같은 판의 첫 제품 줄에만 넣는다.
- 참고 값: 디자인부 디자인비, 목형 발주 금액·목형 단가, 박·수지판 단가. 영업이 [이 값 쓰기].
- 별도 청구 준비비는 첫 출하 거래명세서에 「개발비」 줄로 저절로 들어간다 (한 번만).
- 청구 금액(매출)과 목형·판 제작비(발주·정산 원가)는 따로다.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock
from app.core.errors import BusinessError
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import tools
from app.domain.masterdata.models import Item, Layout, PrepRate
from app.domain.sales import rules
from app.domain.sales.models import Design, QuoteLine, SalesOrderLine

KINDS: tuple[str, ...] = ("design", "die", "plate")
FIELD = {"design": "design_fee", "die": "die_fee", "plate": "plate_fee"}
LABEL = md_rules.PREP_KIND
ZERO = Decimal(0)

Line = QuoteLine | SalesOrderLine


@dataclass
class Ref:
    """참고 값: 담당 부서에서 받은 금액."""

    kind: str
    amount: Decimal
    source: str


def rate(db: Session, kind: str) -> Decimal:
    """준비비 기준 단가: 사용 중이고 적용 시작일이 오늘 이전인 것 중 가장 늦은 것. 없으면 0원."""
    today = clock.today()
    rows = db.scalars(
        select(PrepRate)
        .where(PrepRate.kind == kind, PrepRate.is_active.is_(True))
        .order_by(PrepRate.valid_from.desc().nulls_last(), PrepRate.id.desc())
    )
    r = next((r for r in rows if r.valid_from is None or r.valid_from <= today), None)
    return r.amount if r else ZERO


def fees(line: Line) -> dict[str, Decimal]:
    return {k: getattr(line, FIELD[k]) or ZERO for k in KINDS}


def total(line: Line) -> Decimal:
    return sum(fees(line).values(), ZERO)


def needs_design(lay: Layout | None) -> bool:
    """인쇄하거나 후가공이 있는 판이면 디자인이 필요하다."""
    return lay is not None and (lay.print_method in ("offset", "flexo") or bool(lay.finishes))


def has_design(db: Session, item_id: int) -> bool:
    return (
        db.scalar(
            select(Design.id)
            .where(Design.item_id == item_id, Design.status.in_(rules.DESIGN_USABLE))
            .limit(1)
        )
        is not None
    )


def missing_plates(db: Session, lay: Layout) -> list[tools.SlotKey]:
    """아직 쓸 수 있는 박·형압판·수지판이 없는 칸."""
    keys = [k for k in tools.needed(db, lay) if k[0] in ("MT", "MP")]
    return tools.missing(db, lay.id, keys)


def defaults(db: Session, item: Item, lay: Layout | None, *, first: bool) -> dict[str, Decimal]:
    """새로 만들어야 하는 것만 기준 단가. first = 이 견적·수주에서 그 판의 첫 제품 줄."""
    out = dict.fromkeys(KINDS, ZERO)
    if lay is None:  # 사서 파는 완제품 등 판이 없는 품목
        return out
    if needs_design(lay) and not has_design(db, item.id):
        out["design"] = rate(db, "design")
    if first:
        if tools.tool(db, lay.id, "MD") is None:
            out["die"] = rate(db, "die")
        n = len(missing_plates(db, lay))
        if n:
            out["plate"] = rate(db, "plate") * n
    return out


def set_fees(line: Line, values: dict[str, Decimal | None], billing: str | None = None) -> bool:
    """세 칸과 청구 방식을 넣는다. 바뀌었으면 True."""
    before = (fees(line), line.prep_billing)
    for k in KINDS:
        v = values.get(k)
        if v is None:
            continue
        if v < 0:
            raise BusinessError(f"{LABEL[k]}는 0 이상이어야 해요.")
        setattr(line, FIELD[k], v)
    if billing is not None:
        if billing not in rules.BILLING:
            raise BusinessError("준비비 청구 방식을 골라 주세요.")
        line.prep_billing = billing
    if isinstance(line, QuoteLine):
        line.prep_cost = total(line)
    return (fees(line), line.prep_billing) != before


def parse_fees(data: dict[str, object]) -> dict[str, Decimal | None]:
    """폼 칸(design_fee·die_fee·plate_fee) → {준비비 종류: 금액}. 없는 칸·빈 칸은 None(그대로)."""
    out: dict[str, Decimal | None] = {}
    for kind, name in FIELD.items():
        raw = str(data.get(name) or "").replace(",", "").strip()
        if not raw:
            out[kind] = None
            continue
        try:
            out[kind] = Decimal(raw)
        except ArithmeticError:
            raise BusinessError(f"{LABEL[kind]}는 숫자로 넣어 주세요.") from None
    return out


def _first_flags(lines: Sequence[Line]) -> dict[int, bool]:
    """판마다 첫 제품 줄 (구성품 줄은 빼고)."""
    seen: set[int] = set()
    out: dict[int, bool] = {}
    for ln in lines:
        lay_id = ln.layout_id
        out[id(ln)] = lay_id is None or lay_id not in seen
        if lay_id is not None:
            seen.add(lay_id)
    return out


def fill_defaults(db: Session, lines: Sequence[Line]) -> list[Line]:
    """영업이 아직 고치지 않은 줄을 기준 단가로 다시 채운다. 바뀐 줄을 돌려준다."""
    first = _first_flags(lines)
    changed: list[Line] = []
    for ln in lines:
        if isinstance(ln, QuoteLine) and ln.prep_manual:
            continue
        lay = db.get(Layout, ln.layout_id) if ln.layout_id else None
        values = defaults(db, ln.item, lay, first=first[id(ln)])
        if set_fees(ln, dict(values)):
            changed.append(ln)
    return changed


def refs(db: Session, item: Item, lay: Layout | None) -> list[Ref]:
    """참고 값: 디자인부 디자인비 → 목형 발주 금액(없으면 목형 단가) → 박·수지판 단가."""
    from app.domain.production import die, tooling  # 순환 참조 피하기

    out: list[Ref] = []
    d = db.scalar(
        select(Design)
        .where(Design.item_id == item.id, Design.status != "stopped", Design.design_fee > 0)
        .order_by(Design.version.desc())
        .limit(1)
    )
    if d is not None:
        out.append(Ref("design", d.design_fee, f"디자인부 {d.ver_label}"))
    if lay is None:
        return out
    task = die.active_die(db, lay.id)
    if task is not None and task.cost:
        out.append(Ref("die", Decimal(task.cost), f"목형 발주 {task.code}"))
    else:
        p = tooling.default_price(db, "die", None, lay)
        if p.amount:
            out.append(Ref("die", p.amount, "목형 단가"))
    colors = sum(x or 0 for x in (lay.front_colors, lay.front_spot, lay.back_colors, lay.back_spot))
    plate = sum(
        (
            tooling.default_price(
                db, "foil" if k == "MT" else "resin", None, lay, colors or 1
            ).amount
            for k, _ in missing_plates(db, lay)
        ),
        ZERO,
    )
    if plate:
        out.append(Ref("plate", plate, "박·수지판 단가"))
    return out


# ================================================================ 거래명세서


@dataclass
class Due:
    """아직 청구하지 않은 별도 청구 준비비 한 칸."""

    line: SalesOrderLine
    kind: str
    amount: Decimal

    @property
    def detail(self) -> str:
        return f"{LABEL[self.kind]} {self.line.item.name}"


def billed(db: Session, line_ids: Iterable[int]) -> set[tuple[int, str]]:
    """취소하지 않은 출하에 이미 넣은 (수주 줄, 준비비)."""
    from app.domain.shipping.models import Shipment, ShipmentCharge

    ids = list(line_ids)
    if not ids:
        return set()
    rows = db.execute(
        select(ShipmentCharge.order_line_id, ShipmentCharge.prep_kind)
        .join(Shipment, Shipment.id == ShipmentCharge.shipment_id)
        .where(ShipmentCharge.order_line_id.in_(ids), Shipment.status != "cancelled")
    )
    return {(a, b) for a, b in rows if a is not None and b is not None}


def unbilled(db: Session, lines: Sequence[SalesOrderLine]) -> list[Due]:
    """별도 청구이고 0원보다 크고 아직 명세서에 넣지 않은 준비비."""
    live = [
        ln
        for ln in lines
        if ln.demand_kind == "order" and ln.status != "cancelled" and ln.prep_billing == "separate"
    ]
    done = billed(db, (ln.id for ln in live))
    return [
        Due(ln, k, v)
        for ln in live
        for k, v in fees(ln).items()
        if v > 0 and (ln.id, k) not in done
    ]
