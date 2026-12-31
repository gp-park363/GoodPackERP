"""준비비 (12/24): 디자인비·목형비·박·수지판비 등을 견적에서 한 번 정한다.

- 항목 (12/26): 세 가지로 고정하지 않는다. 코드표 「준비비 항목」(prep_kind)에서 영업이 골라 더한다
  (샘플비·교정비 …). 줄마다 항목 하나에 금액 하나(PrepFee).
- 저절로 채우는 항목은 디자인비·목형비·박·수지판비(AUTO)뿐이다.

- 금액과 청구 방식(별도 청구·단가 포함·무상)은 영업이 정한다. 견적 → 발주서로 그대로 넘어간다.
- 기본값 = 준비비 기준 단가(영업, PrepRate). 이미 쓸 수 있는 디자인·목형·판이 있으면 0원,
  기준 단가가 없어도 0원. 목형비·박·수지판비는 판에 하나라 같은 판의 첫 제품 줄에만 넣는다.
- 참고 값: 디자인부 디자인비, 목형 발주 금액·목형 단가, 박·수지판 단가. 영업이 [이 값 쓰기].
- 별도 청구 준비비는 첫 출하 거래명세서에 「개발비」 줄로 저절로 들어간다 (한 번만).
- 청구 금액(매출)과 목형·판 제작비(발주·정산 원가)는 따로다.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock
from app.core.errors import BusinessError
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import tools
from app.domain.masterdata.models import CodeValue, Item, Layout, PrepRate
from app.domain.sales import rules
from app.domain.sales.models import Design, PrepFee, QuoteLine, SalesOrderLine

CODE_TYPE = "prep_kind"
AUTO: tuple[str, ...] = ("design", "die", "plate")  # 기준 단가로 저절로 채우는 항목
KINDS = AUTO  # 예전 이름 (저절로 채우는 세 항목)
LABEL = md_rules.PREP_KIND  # 코드표가 비었을 때의 이름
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


def labels(db: Session) -> dict[str, str]:
    """준비비 항목 이름 (코드표 순서, 사용 안 함 포함). 코드표에 없는 기본 세 항목도 채운다."""
    rows = db.scalars(
        select(CodeValue)
        .where(CodeValue.type == CODE_TYPE)
        .order_by(CodeValue.sort_order, CodeValue.code)
    )
    out = {c.code: c.name for c in rows}
    for k, v in LABEL.items():
        out.setdefault(k, v)
    return out


def line_labels(names: Mapping[str, str], line: Line) -> dict[str, str]:
    """이 줄의 항목 이름까지: 견적에서 직접 넣은 「기타」 이름(PrepFee.name)이 먼저 (12/31)."""
    return {**names, **{f.kind: f.label(names) for f in line.prep_fees}}


def base_kind(kind: str) -> str:
    """기타가 여럿이면 etc, etc2, etc3 … → 코드표의 항목 etc."""
    return kind.rstrip("0123456789")


def kinds(db: Session) -> dict[str, str]:
    """고를 수 있는 준비비 항목 (사용 중인 것, 코드표 순서)."""
    rows = list(
        db.scalars(
            select(CodeValue)
            .where(CodeValue.type == CODE_TYPE, CodeValue.is_active.is_(True))
            .order_by(CodeValue.sort_order, CodeValue.code)
        )
    )
    return {c.code: c.name for c in rows} or dict(LABEL)


def rates(db: Session, kinds_: Iterable[str]) -> dict[str, Decimal]:
    """항목마다 기준 단가 (없으면 빼고). 화면에서 항목을 더할 때 먼저 넣는 값."""
    return {k: v for k in kinds_ if (v := rate(db, k))}


def fees(line: Line) -> dict[str, Decimal]:
    """{항목: 금액} (줄에 넣은 순서)."""
    return {f.kind: f.amount for f in line.prep_fees}


def fee(line: Line, kind: str) -> Decimal:
    return next((f.amount for f in line.prep_fees if f.kind == kind), ZERO)


def total(line: Line) -> Decimal:
    return sum(fees(line).values(), ZERO)


def needs_design(lay: Layout | None) -> bool:
    """인쇄하거나 후가공이 있는 판이면 디자인이 필요하다."""
    return lay is not None and (lay.print_method in md_rules.PRINTED or bool(lay.finishes))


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
    """새로 만들어야 하는 것만 기준 단가. first = 이 견적·발주서에서 그 판의 첫 제품 줄."""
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


def _put(line: Line, kind: str, amount: Decimal) -> None:
    """항목 하나를 넣거나 고친다. 0원이면 뺀다."""
    if amount < 0:
        raise BusinessError(f"{LABEL.get(kind, kind)}는 0 이상이어야 해요.")
    row = next((f for f in line.prep_fees if f.kind == kind), None)
    if amount == 0:
        if row is not None:
            line.prep_fees.remove(row)
        return
    if row is None:
        seq = max((f.seq for f in line.prep_fees), default=0) + 10
        line.prep_fees.append(PrepFee(kind=kind, amount=amount, seq=seq))
    else:
        row.amount = amount


def _billing(line: Line, billing: str | None) -> None:
    if billing is not None:
        if billing not in rules.BILLING:
            raise BusinessError("준비비 청구 방식을 골라 주세요.")
        line.prep_billing = billing


def set_fees(line: Line, values: dict[str, Decimal | None], billing: str | None = None) -> bool:
    """준 항목만 고친다(None = 그대로, 0 = 뺀다). 청구 방식도. 바뀌었으면 True."""
    before = (fees(line), line.prep_billing)
    for k, v in values.items():
        if v is not None:
            _put(line, k, v)
    _billing(line, billing)
    if isinstance(line, QuoteLine):
        line.prep_cost = total(line)
    return (fees(line), line.prep_billing) != before


def replace_fees(
    line: Line, values: Sequence[tuple[str, Decimal]], billing: str | None = None
) -> bool:
    """줄의 준비비를 준 항목들로 바꾼다 (화면의 준비비 표 [저장]). 없는 항목은 뺀다."""
    seen: set[str] = set()
    for k, _ in values:
        if k in seen:
            raise BusinessError(f"준비비 항목 {LABEL.get(k, k)}이(가) 두 번 있어요.")
        seen.add(k)
    before = (fees(line), line.prep_billing)
    for f in [f for f in line.prep_fees if f.kind not in seen]:
        line.prep_fees.remove(f)
    for k, v in values:
        _put(line, k, v)
    for i, (k, _) in enumerate(values):  # 화면 순서대로
        row = next((f for f in line.prep_fees if f.kind == k), None)
        if row is not None:
            row.seq = (i + 1) * 10
    _billing(line, billing)
    if isinstance(line, QuoteLine):
        line.prep_cost = total(line)
    return (fees(line), line.prep_billing) != before


def _money(raw: object, what: str) -> Decimal | None:
    text = str(raw or "").replace(",", "").strip()
    if not text:
        return None
    try:
        return Decimal(text)
    except ArithmeticError:
        raise BusinessError(f"{what}는 숫자로 넣어 주세요.") from None


def parse_fees(data: dict[str, object]) -> dict[str, Decimal | None]:
    """폼 칸 fee-<항목> → {항목: 금액}. 빈 칸은 None(그대로). [이 값 쓰기] 같은 한 항목 저장."""
    return {
        str(k).removeprefix("fee-"): _money(v, LABEL.get(str(k)[4:], "준비비"))
        for k, v in data.items()
        if str(k).startswith("fee-")
    }


def parse_rows(data: Any, prefix: str = "") -> list[tuple[str, Decimal]] | None:
    """준비비 표 폼(prep_kind·prep_amount 여러 줄) → [(항목, 금액)]. 표가 없는 폼이면 None.

    data = 폼(getlist를 쓰는 MultiDict). 항목을 고르지 않았거나 금액이 빈 줄은 건너뛴다."""
    if not hasattr(data, "getlist") or f"{prefix}prep_rows" not in data:
        return None
    kinds_ = data.getlist(f"{prefix}prep_kind")
    amounts = data.getlist(f"{prefix}prep_amount")
    out: list[tuple[str, Decimal]] = []
    for k, a in zip(kinds_, amounts, strict=False):
        v = _money(a, "준비비")
        if str(k).strip() and v is not None:
            out.append((str(k).strip(), v))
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
        values = defaults(db, ln.item, lay, first=first[id(ln)])  # 저절로 채우는 세 항목만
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
    label: str = ""

    @property
    def detail(self) -> str:
        return f"{self.label or LABEL.get(self.kind, self.kind)} {self.line.item.name}"


def billed(db: Session, line_ids: Iterable[int]) -> set[tuple[int, str]]:
    """취소하지 않은 출하에 이미 넣은 (발주서 줄, 준비비)."""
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
    names = labels(db)
    return [
        Due(ln, f.kind, f.amount, f.label(names))
        for ln in live
        for f in ln.prep_fees
        if f.amount > 0 and (ln.id, f.kind) not in done
    ]
