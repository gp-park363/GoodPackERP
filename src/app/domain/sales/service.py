"""견적·디자인·발주서 서비스 (설계서 7·10.2·13장, 개발 계획 M2).

- 견적: 품목·판 구성에서 산출 입력을 채우고, 수량 구간별로 calc.quote.estimate를 돌려 저장한다.
- 디자인(PP01): 접수 → 작업 중 → 시안 발송 → 수정 요청 → 컨펌 완료 → 확정.
  컨펌은 일시·컨펌자·시안 파일로 고정한다.
- 발주서: 견적 원클릭 전환, 구성품 속지 자동 추가, 1차 확정 → 라인별 납기 최종 확정
  (변경 검토 3.1). 생산 확정 검증(7.3)과 판 구성 탭(Job 예상)은 check_order.
  생산 확정(스케줄잡, release.py)이 Job·준비 작업 저장을 ORDER_RELEASED_HOOKS로 넘긴다.

미결 값(마진율·수량 구간·청구 방식 …)은 core.setting에서 읽는다.
"""

from calendar import monthrange
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import false, func, or_, select
from sqlalchemy.orm import Session, object_session

from app.calc import job as job_calc
from app.calc import layout as layout_calc
from app.calc import loss as loss_calc
from app.calc import quote as quote_calc
from app.calc import routing as routing_calc
from app.core import activity, audit, clock, notify, numbering, setting
from app.core.auth.service import users_with_permission
from app.core.context import current_actor
from app.core.errors import BusinessError, NotFoundError
from app.core.files import FileObject
from app.domain.masterdata import dielines, tools
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import service as md
from app.domain.masterdata.models import (
    Customer,
    CustomerAddress,
    Item,
    Layout,
    LayoutLine,
    LayoutTool,
    MaterialPrice,
    ProcessDetail,
    ProcessRate,
    ProductComponent,
    RoutingLine,
)
from app.domain.masterdata.sheet_size import NO_SIZE, SheetSize
from app.domain.sales import notes as order_notes
from app.domain.sales import permissions as perm
from app.domain.sales import prep, rules
from app.domain.sales.models import (
    CipData,
    DeliveryCall,
    Design,
    DesignProof,
    DesignRequest,
    DesignRequestItem,
    PrepFee,
    Quote,
    QuoteLine,
    QuoteOption,
    QuoteOptionBox,
    QuoteOptionTier,
    QuoteTier,
    QuoteVersion,
    SalesOrder,
    SalesOrderLine,
)

PRODUCT = ("F", "I")
PRINTED = md_rules.PRINTED


def _get[T](db: Session, model: type[T], id_: Any, what: str) -> T:
    obj = db.get(model, id_) if id_ is not None else None
    if obj is None:
        raise NotFoundError(f"{what}을(를) 찾을 수 없어요.")
    return obj


def _customer(db: Session, customer_id: Any) -> Customer:
    c = db.get(Customer, customer_id) if customer_id else None
    if c is None or not c.is_active:
        raise BusinessError("고객사를 찾을 수 없어요.")
    return c


def _product(db: Session, item_id: Any, customer_id: int | None = None) -> Item:
    item = _get(db, Item, item_id, "품목")
    if item.category not in PRODUCT:
        raise BusinessError(f"{item.code}은(는) 완제품·구성품이 아니에요.")
    if not item.is_active:
        raise BusinessError(f"{item.code}은(는) 사용 안 함 품목이에요.")
    if customer_id is not None and item.customer_id != customer_id:
        raise BusinessError(f"{item.code}은(는) 다른 고객의 품목이에요.")
    return item


def is_printed(obj: Item | Layout) -> bool:
    return obj.print_method in PRINTED


def needs_design(obj: Item | Layout) -> bool:
    """디자인(시안 컨펌·디자인실 확정)이 필요한 품목: 인쇄하거나, 무지라도 후가공(박·형압 등)이
    있으면. 코팅만 있는 무지는 필요 없다 (12/18). 디자인실이 인쇄 사양·코팅·후가공을 확정한다.
    판 사양이라 판을 주면 그 판으로 본다 (12/24)."""
    return is_printed(obj) or bool(obj.finishes)


def plate_of(line: Any) -> Layout | None:
    """견적 줄·발주서 라인이 쓰는 판: 고른 판, 없으면 제품의 기준 판 (12/24 판 먼저 구조)."""
    return line.layout if line.layout is not None else line.item.plate


# ================================================================ 산출 입력 (13.2)


def sheet_unit_price(db: Session, sheet: Item | None, size: SheetSize) -> Decimal:
    """이 규격 시트 1매 단가 기본값: 원지·원단 표준 단가(공급사별 지종·평량/골·규격) 중 가장 싼 것.
    매 그대로, 연 ÷ 500, ㎡·kg은 시트 면적.
    단가가 없으면 0. 견적에서는 공급사별 후보(sheet_price_options)에서 바꿔 고를 수 있다."""
    opts = md.sheet_price_options(db, sheet, size)
    return opts[0].per_sheet if opts else Decimal(0)


def _rate(db: Session, line: RoutingLine) -> ProcessRate | None:
    """공정단가표에서 가장 잘 맞는 줄: 공정 + 세부 공정 + (외주면) 외주처, 없으면 공정만."""
    rows = db.scalars(
        select(ProcessRate).where(
            ProcessRate.process_code == line.process_code, ProcessRate.is_active.is_(True)
        )
    ).all()

    # 세부 공정이 빈 줄은 기본 세부 공정 (12/18: 접착 → 단면접착)
    detail_id = line.process_detail_id or md.marked_default_detail_id(db, line.process_code)

    def score(r: ProcessRate) -> int:
        if r.process_detail_id not in (None, detail_id):
            return -1
        want_partner = line.partner_id if line.is_outsourced else None
        if r.partner_id not in (None, want_partner):
            return -1
        return (r.process_detail_id is not None) * 2 + (r.partner_id is not None)

    scored = sorted(((score(r), r.id, r) for r in rows if score(r) >= 0), reverse=True)
    return scored[0][2] if scored else None


def plate_unit_price(db: Session, spec: Item | Layout | None = None) -> Decimal:
    """판 단가 (12/31, 가이드 2.1) = 판재 단가(사용 판재, 없으면 판형의 판 단가) + 출력비.
    판형은 판의 칼사이즈·골로 저절로 (md.press_of). 판이 없으면 대국전."""
    plate = spec.plate if isinstance(spec, Item) else spec
    return md.plate_price(db, md.press_of(db, plate) if plate is not None else "dg").total


def plate_count(obj: Item | Layout | None) -> int:
    """오프셋·UV 계획 판 수 = Σ 면별 도수 (7.5). 플렉소 수지판은 자산이라 판비에 넣지 않는다."""
    if obj is None or obj.print_method not in routing_calc.PLATE_PRINTS:
        return 0
    return job_calc.plate_count(
        [
            job_calc.PrintSide(obj.front_colors or 0, obj.front_spot or 0),
            job_calc.PrintSide(obj.back_colors or 0, obj.back_spot or 0),
        ]
    )


def option_plate_count(o: QuoteOption) -> int:
    """견적 안의 판 수: 특별색까지, 인쇄 2는 방식이 다를 수 있다 (12/31)."""
    front = (o.front_colors, o.front_spot, o.front_special)
    back = (o.back_colors, o.back_spot, o.back_special)
    sides = ((o.print_method, front), (o.back_method or o.print_method, back))
    return sum(n or 0 for m, ns in sides if m in routing_calc.PLATE_PRINTS for n in ns)


@dataclass
class RoutingCost:
    processes: list[quote_calc.ProcessCost]
    yield_: Decimal
    missing_rates: list[str]


def routing_cost(db: Session, item_id: int, layout_id: int | None = None) -> RoutingCost:
    """라우팅 줄마다 공정단가표를 찾아 견적 공정비 입력과 누적 수율을 만든다.
    OP00(판)은 판비로 따로 계산한다. 로스율: 라우팅 줄 값 → 공정단가표 표준 로스율 (4.5).
    공정 = 판의 공정(layout_id, 없으면 기준 판) + 제품의 공정 (12/24)."""
    if layout_id is None:
        lines = md.routing_lines(db, item_id)
    else:
        lines = md.job_routing_lines(db, layout_id, item_id)
    procs: list[quote_calc.ProcessCost] = []
    losses: list[Decimal] = []
    missing: list[str] = []
    for ln in lines:
        rate = _rate(db, ln)
        label = f"{ln.process_code} {ln.process.name}" + (f" {ln.detail.name}" if ln.detail else "")
        if ln.process.uses_sheet and not ln.process.after_split:
            lr = (
                ln.loss_rate if ln.loss_rate is not None else (rate.std_loss_rate if rate else None)
            )
            if lr:
                losses.append(lr)
        if ln.process_code == "OP00":
            continue
        if rate is None:
            missing.append(label)
            continue
        procs.append(
            quote_calc.ProcessCost(
                label,
                rate.base_fee,
                rate.unit_price,
                rate.min_charge,
                quote_calc.UNIT_BASIS.get(rate.unit_code, "ea"),
                pre_split=not ln.process.after_split,
                material_price=rate.material_price or Decimal(0),
                material_basis=_material_basis(rate),
            )
        )
    decimals = setting.get(db, setting.YIELD_DECIMALS)
    return RoutingCost(procs, loss_calc.cumulative_yield(losses, decimals), missing)


REF_QTY = 1000  # 공정 변경 알림의 원가 비교 기준 수량


def item_unit_cost(db: Session, item: Item, qty: int = REF_QTY) -> Decimal | None:
    """품목의 지금 라우팅으로 본 개당 제조원가 (기준 판 구성·원지·판 단가). 계산할 수 없으면 None.
    공정 변경 전후 비교용이라 견적과 같은 식을 쓰되 마진·준비비는 넣지 않는다."""
    lay = db.get(Layout, item.base_layout_id) if item.base_layout_id else None
    up = next((ll.up for ll in lay.lines if ll.item_id == item.id), 1) if lay else 1
    sheet_id = (lay.sheet_item_id if lay else None) or item.base_sheet_item_id
    sheet = db.get(Item, sheet_id) if sheet_id else None
    liner = db.get(Item, lay.liner_item_id) if lay and lay.liner_item_id else None
    size = lay.size if lay else item.size
    liner_size = lay.liner_size if lay else item.liner_size
    rc = routing_cost(db, item.id, lay.id if lay else None)
    spec = lay or item
    try:
        r = quote_calc.estimate(
            quote_calc.QuoteInput(
                colors=colors_of(spec),
                sheet_area=sheet_area_m2(size),
                qty=qty,
                up=up,
                yield_=rc.yield_,
                spare_sheets=0,
                sheet_price=sheet_unit_price(db, sheet, size),
                liner_price=sheet_unit_price(db, liner, liner_size) if liner else Decimal(0),
                allocation_ratio=Decimal(1),
                plates=plate_count(spec),
                plate_price=plate_unit_price(db, spec),
                processes=rc.processes,
                component_unit_cost=component_unit_cost(db, item),
                prep_cost_included=Decimal(0),
                margin_rate=Decimal(0),
            )
        )
    except ValueError, ZeroDivisionError:
        return None
    return r.unit_cost


def _material_basis(rate: ProcessRate) -> quote_calc.Basis | None:
    b = rate.material_basis
    return b if b in ("plate", "sheet", "sheet_color", "m2", "ea") else None  # type: ignore[return-value]


def colors_of(obj: Item | Layout | None) -> int:
    """인쇄 도수 합 (매×도수 기준). 무지면 0. 판 사양이라 판을 주면 그 판의 도수 (12/24)."""
    if obj is None or obj.print_method not in PRINTED:
        return 0
    return sum(x or 0 for x in (obj.front_colors, obj.front_spot, obj.back_colors, obj.back_spot))


def sheet_area_m2(size: SheetSize) -> Decimal:
    return size.area_m2 or Decimal(0)


def _components(db: Session, item_id: int) -> list[ProductComponent]:
    return list(
        db.scalars(
            select(ProductComponent)
            .where(ProductComponent.parent_item_id == item_id)
            .order_by(ProductComponent.seq)
        )
    )


def component_unit_cost(db: Session, item: Item) -> Decimal:
    """구성비 = Σ 구매 구성품(패드·구매 속지) 단가 × 개수 (v1.4 3.3).
    같은 판·별도 생산 속지는 판 구성 배부 몫으로 제품 단가에 들어간다."""
    total = Decimal(0)
    for b in _components(db, item.id):
        child = b.child
        if b.supply != "buy":
            continue
        price = db.scalars(
            select(MaterialPrice.unit_price)
            .where(MaterialPrice.item_id == child.id, MaterialPrice.is_active.is_(True))
            .order_by(MaterialPrice.id.desc())
        ).first()
        total += (price or Decimal(0)) * b.qty
    return total


def layout_line_of(lay: Layout | None, item_id: int) -> Any:
    if lay is None:
        return None
    return next((ln for ln in lay.lines if ln.item_id == item_id), None)


# ================================================================ 견적


def quote_ratio(db: Session, lay: Layout | None, item_id: int) -> Decimal:
    """견적 배부 비율 기본값 = 품목 배부 비율 + 같은 판에 앉은 구성품(속지) 배부 비율.

    세트(박스 + 속지 같은 판)는 박스 단가에 속지 몫까지 들어가야 하므로 시트 몫을 합친다.
    """
    ll = layout_line_of(lay, item_id)
    if lay is None or ll is None:
        return Decimal(1)
    if ll.is_accessory:  # 부속품: 시트 몫은 본체로 (3.9 R2)
        return Decimal(0)
    total = ll.allocation_ratio or Decimal(0)
    for b in _components(db, item_id):
        child = layout_line_of(lay, b.child_item_id)
        if child is not None:
            total += child.allocation_ratio or Decimal(0)
    return min(total, Decimal(1)) or Decimal(1)


def create_quote(db: Session, values: dict[str, Any]) -> Quote:
    cust = _customer(db, values.get("customer_id"))
    today = values.get("quote_date") or clock.today()
    kind = values.get("valid_kind") or ("date" if values.get("valid_until") else "month")
    q = Quote(
        code=numbering.next_number(db, "quote", date=today),
        customer_id=cust.id,
        quote_date=today,
        address_id=_address(db, cust.id, values.get("address_id")),
        valid_kind=kind,
        valid_until=_valid_until(kind, today, values.get("valid_until")),
        margin_rate=_margin(db, values.get("margin_rate")),
        note=values.get("note"),
        default_tiers=_tiers_text(values.get("default_tiers")),
        status="draft",
    )
    db.add(q)
    db.flush()
    audit.record(db, "create", "quote", q.id, summary=q.code)
    return q


def _address(db: Session, customer_id: int, address_id: Any) -> int | None:
    """납품 주소: 이 고객의 것만."""
    if not address_id:
        return None
    a = db.get(CustomerAddress, int(address_id))
    if a is None or a.customer_id != customer_id:
        raise BusinessError("이 고객의 납품 주소에서 골라 주세요.")
    return a.id


def _margin(db: Session, v: Decimal | None) -> Decimal:
    """목표 마진율. 비우면 설정값. 단가 = 원가 ÷ (1 − 마진율)이라 100%는 안 된다."""
    m = v if v is not None else setting.get(db, setting.QUOTE_MARGIN_RATE)
    if not (0 <= m < 1):
        raise BusinessError("목표 마진율은 0% 이상 100% 미만이어야 해요.")
    return m


def _valid_until(kind: str, start: date, chosen: date | None) -> date | None:
    """유효 기간 → 마지막 날. 원자재 가격 변동 전까지면 날짜가 없다."""
    if kind not in rules.VALID_KIND:
        raise BusinessError("유효 기간을 목록에서 골라 주세요.")
    if kind == "price":
        return None
    if kind == "month":  # 다음 달 같은 날, 없으면 그달 말일
        year, month = (start.year + start.month // 12, start.month % 12 + 1)
        return date(year, month, min(start.day, monthrange(year, month)[1]))
    if chosen is None:
        raise BusinessError("유효 기간의 날짜를 골라 주세요.")
    if chosen < start:
        raise BusinessError("유효 기간은 견적일보다 빠를 수 없어요.")
    return chosen


def _tiers_text(text: str | None) -> str | None:
    """수량 구간 기본값 (12/15): 검사해서 '1,000, 3,000' 꼴로. 비우면 설정값을 쓴다."""
    if not text or not str(text).strip():
        return None
    try:
        qtys = quote_calc.parse_tiers(str(text))
    except ValueError as e:
        raise BusinessError(str(e)) from e
    return " / ".join(f"{n:,}" for n in qtys)


def quote_tiers(db: Session, q: Quote) -> str:
    return q.default_tiers or setting.get(db, setting.QUOTE_TIERS)


def _quote_editable(q: Quote) -> None:
    if q.status != "draft":
        raise BusinessError(
            "작성 상태 견적만 고칠 수 있어요.", "'다시 작성'으로 되돌린 뒤 고쳐 주세요."
        )
    if (db := object_session(q)) is not None:
        revive_quote_plates(db, q)  # 기한이 지나 멈춘 판이 있으면 다시 쓴다 (12/25)


def update_quote(db: Session, q: Quote, values: dict[str, Any]) -> Quote:
    _quote_editable(q)
    keys = ("note", "valid_kind", "valid_until", "margin_rate", "address_id", "default_tiers")
    before = [getattr(q, k) for k in keys]
    if "note" in values:
        q.note = values["note"]
    if kind := values.get("valid_kind") or ("date" if values.get("valid_until") else None):
        q.valid_until = _valid_until(kind, q.quote_date, values.get("valid_until"))
        q.valid_kind = kind
    if "margin_rate" in values:
        q.margin_rate = _margin(db, values["margin_rate"])
    if "address_id" in values:
        q.address_id = _address(db, q.customer_id, values["address_id"])
        db.flush()
        db.refresh(q, ["address"])
    if "default_tiers" in values:
        q.default_tiers = _tiers_text(values["default_tiers"])
    if [getattr(q, k) for k in keys] == before:
        return q
    db.flush()
    for ln in q.lines:
        recalc_line(db, q, ln)
    audit.record(db, "update", "quote", q.id, summary=q.code)
    return q


def add_quote_line(
    db: Session, q: Quote, item_id: int, layout_id: int | None = None, tiers: str | None = None
) -> QuoteLine:
    """품목을 넣으면 기준 판 구성·조·배부 비율·시트 단가·판 수를 채운다 (나중에 고칠 수 있다)."""
    _quote_editable(q)
    item = _product(db, item_id, q.customer_id)
    lay = (
        db.get(Layout, layout_id or item.base_layout_id)
        if (layout_id or item.base_layout_id)
        else None
    )
    if layout_id and lay is None:
        raise NotFoundError("판 구성을 찾을 수 없어요.")
    ll = layout_line_of(lay, item.id)
    if lay is not None and ll is None:
        raise BusinessError(f"판 구성 {lay.code}에 {item.code}이(가) 없어요.")
    line = QuoteLine(
        quote_id=q.id,
        seq=(max((ln.seq for ln in q.lines), default=0) + 10),
        item_id=item.id,
        spare_sheets=setting.get(db, setting.DEFAULT_SPARE_SHEETS),
        prep_billing=setting.get(db, setting.PREP_COST_BILLING),
        design_id=latest_design_id(db, item.id),
        **_derived(db, item, lay),
    )
    q.lines.append(line)
    db.flush()
    prep.fill_defaults(db, q.lines)  # 준비비 기준 단가 (12/24)
    set_tiers(db, q, line, tiers or quote_tiers(db, q))
    audit.record(db, "add_line", "quote", q.id, summary=f"{q.code} {item.code}")
    return line


def refresh_prep(db: Session, q: Quote) -> None:
    """판 묶음이 바뀐 뒤 영업이 고치지 않은 줄의 준비비를 기준 단가로 다시 채운다 (12/24)."""
    for ln in prep.fill_defaults(db, q.lines):
        if isinstance(ln, QuoteLine) and ln.prep_billing == "included":
            recalc_line(db, q, ln)


def _prep_text(db: Session, line: QuoteLine | SalesOrderLine) -> str:
    names = prep.labels(db)
    items = " · ".join(f"{f.label(names)} {f.amount:,.0f}" for f in line.prep_fees)
    return f"{items or '없음'} ({rules.BILLING[line.prep_billing]})"


def set_quote_prep(
    db: Session,
    q: Quote,
    line: QuoteLine,
    values: dict[str, Any] | None,
    billing: str | None,
    rows: list[tuple[str, Decimal]] | None = None,
) -> bool:
    """견적 줄 준비비 (영업, 12/24): 항목 + 청구 방식. 고친 줄은 기준 단가로 다시 채우지 않는다.

    rows = 준비비 표 전체(12/26, 항목을 골라 더한다), values = 몇 항목만([이 값 쓰기])."""
    _quote_editable(q)
    _check_prep_kinds(db, [k for k, _ in rows or []] + list(values or {}))
    before = prep.fees(line), line.prep_billing
    if rows is not None:
        prep.replace_fees(line, rows, billing)
    else:
        prep.set_fees(line, values or {}, billing)
    changed = (prep.fees(line), line.prep_billing) != before
    if not changed:
        return False
    line.prep_manual = True
    db.flush()
    recalc_line(db, q, line)
    audit.record(
        db,
        "prep",
        "quote",
        q.id,
        summary=f"{q.code} {line.item.code} 준비비 {_prep_text(db, line)}",
    )
    return True


def _check_prep_kinds(db: Session, kinds: list[str]) -> None:
    known = prep.labels(db)
    bad = [k for k in kinds if k not in known and prep.base_kind(k) not in known]
    if bad:
        raise BusinessError(f"준비비 항목이 코드표에 없어요: {', '.join(bad)}")
    twice = next((k for i, k in enumerate(kinds) if k in kinds[:i]), None)
    if twice:
        raise BusinessError(
            f"준비비 항목 {known.get(twice, twice)}이(가) 두 번 있어요. 한 줄로 합쳐 주세요."
        )


def _derived(db: Session, item: Item, lay: Layout | None) -> dict[str, Any]:
    """제품 사양·판 구성에서 가져오는 산출 입력 (확정값이 있으면 확정값, 없으면 요청값)."""
    ll = layout_line_of(lay, item.id)
    sheet_id = (lay.sheet_item_id if lay else None) or item.base_sheet_item_id
    sheet = db.get(Item, sheet_id) if sheet_id else None
    liner_id = (lay.liner_item_id if lay else None) or item.base_liner_item_id
    liner = db.get(Item, liner_id) if liner_id else None
    # 판 구성의 규격, 없으면 제품 규격. 원지와 합지 원단은 규격이 다를 수 있다 (12/20)
    size = lay.size if lay else item.size
    liner_size = (lay.liner_size if lay else None) or item.liner_size
    if liner is None:
        liner_size = NO_SIZE
    return {
        "sheet_length": size.length if size else None,
        "sheet_width": size.width if size else None,
        "liner_length": liner_size.length,
        "liner_width": liner_size.width,
        "layout_id": lay.id if lay else None,
        "up": ll.up if ll else 1,
        "allocation_ratio": quote_ratio(db, lay, item.id),
        "sheet_item_id": sheet.id if sheet else None,
        "sheet_price": sheet_unit_price(db, sheet, size),
        "liner_item_id": liner.id if liner else None,
        "liner_price": sheet_unit_price(db, liner, liner_size),
        "plates": plate_count(lay or item),  # 판의 도수 (디자인부 확정값, 없으면 요청값)
        "plate_price": plate_unit_price(db, lay or item),
        "component_unit_cost": component_unit_cost(db, item),
        **_basis(item, lay),
    }


def _basis(item: Item, lay: Layout | None) -> dict[str, Any]:
    spec = lay or item
    return {
        "spec_rev": item.spec_rev,
        "print_basis": md.print_source(spec) if needs_design(spec) else None,
        "layout_basis": ("confirmed" if lay.status == "confirmed" else "draft") if lay else None,
    }


BASIS_LABEL = {"confirmed": "확정값", "requested": "요청값", "draft": "작성 중(요청값)"}


def stale_reasons(line: QuoteLine) -> list[str]:
    """산출 뒤 바뀐 기준: 사양 차수, 인쇄 사양 확정, 판 구성 확정 (v1.4 3.12)."""
    now = _basis(line.item, line.layout)
    out = []
    if line.spec_rev is not None and now["spec_rev"] != line.spec_rev:
        out.append(f"사양 {line.spec_rev}차 → {now['spec_rev']}차")
    if line.print_basis and now["print_basis"] != line.print_basis:
        out.append(f"인쇄 사양 {BASIS_LABEL[line.print_basis]} → {BASIS_LABEL[now['print_basis']]}")
    if line.layout_basis and now["layout_basis"] != line.layout_basis:
        out.append(
            f"판 구성 {BASIS_LABEL[line.layout_basis]} → "
            f"{BASIS_LABEL.get(now['layout_basis'] or '', '없음')}"
        )
    size = line.layout.size if line.layout else line.item.size
    if line.size != size:
        out.append(f"시트 {line.size_text or '규격 없음'} → {size.text or '규격 없음'}")
    liner = (line.layout.liner_size if line.layout else None) or line.item.liner_size
    if line.liner_item_id and line.liner_size != liner:
        out.append(f"원단 {line.liner_size.text or '규격 없음'} → {liner.text or '규격 없음'}")
    now_plates = plate_count(plate_of(line))
    if line.plates != now_plates:
        out.append(f"판 수 {line.plates} → {now_plates} (도수)")
    return out


def refresh_quote_line(db: Session, q: Quote, line: QuoteLine) -> QuoteLine:
    """'다시 산출': 지금 사양·인쇄 사양·판 구성으로 산출 입력을 다시 가져와 계산한다.
    영업이 고친 단가 조정(price_override)은 그대로 둔다."""
    _quote_editable(q)
    lay = line.layout
    if lay is not None and lay.status == "stopped":
        lay = None
    for k, v in _derived(db, line.item, lay).items():
        setattr(line, k, v)
    db.flush()
    recalc_line(db, q, line)
    audit.record(db, "refresh_line", "quote", q.id, summary=f"{q.code} {line.item.code} 다시 산출")
    return line


def designate_quote_layout(db: Session, q: Quote, picks: list[tuple[int, int, bool]]) -> Layout:
    """견적에서 판 구성 지정 (12/15, 3.9 R2): 고른 견적 줄(줄 id, 조, 부속품)로 판 구성을 만든다.
    같은 고객·유형·원지·원단·공정(탈지까지)끼리만. 코드는 임시, 목형실이 확정할 때 정식 코드.
    고른 줄은 이 판 구성의 조·배부 비율·시트로 다시 계산한다 (부속품은 배부 0, 몫은 본체로)."""
    _quote_editable(q)
    by_id = {ln.id: ln for ln in q.lines}
    items: list[tuple[int, int]] = []
    accessory: set[int] = set()
    for line_id, up, acc in picks:
        ln = by_id.get(line_id)
        if ln is None:
            raise NotFoundError("견적 줄을 찾을 수 없어요.")
        if any(i == ln.item_id for i, _ in items):
            continue
        items.append((ln.item_id, up))
        if acc:
            accessory.add(ln.item_id)
    if not items:
        raise BusinessError("앉힐 줄을 골라 주세요.")
    if len(accessory) == len(items):
        raise BusinessError("부속품만 골랐어요. 본체 제품을 같이 골라 주세요.")
    lay = md.create_layout_from_items(
        db, q.customer_id, items, accessory_ids=accessory, quote=(q.id, q.code)
    )
    for ln in q.lines:
        if layout_line_of(lay, ln.item_id) is None:
            continue
        ln.layout = lay
        for k, v in _derived(db, ln.item, lay).items():
            setattr(ln, k, v)
        db.flush()
        recalc_line(db, q, ln)
    audit.record(db, "layout", "quote", q.id, summary=f"{q.code} 판 구성 지정 {lay.code}")
    _stop_unused_quote_plates(db, q)
    refresh_prep(db, q)
    link_quote_layouts(db, q)
    return lay


def quote_layouts(db: Session, q: Quote) -> list[Layout]:
    """이 견적에서 만든 판 구성 (목형실 확정 전이면 임시 코드). 중지한 것은 뺀다."""
    return list(
        db.scalars(
            select(Layout)
            .where(Layout.quote_id == q.id, Layout.status != "stopped")
            .order_by(Layout.id)
        )
    )


def link_quote_layouts(db: Session, q: Quote) -> None:
    """견적에서 판을 다시 짜면 (12/24 의뢰 분리) 진행 중인 목형 의뢰의 중지된 판을 같은 제품이 앉은
    지금 판으로 바꾼다. 이미 그 의뢰에 든 판은 다시 넣지 않는다."""
    reqs = list(
        db.scalars(
            select(DesignRequest).where(
                DesignRequest.quote_id == q.id,
                DesignRequest.kind == "die",
                DesignRequest.status.in_(rules.REQUEST_ACTIVE),
            )
        )
    )
    if not reqs:
        return
    current = [ln.layout for ln in q.lines if ln.layout is not None]
    for r in reqs:
        have = {ri.dieline_set_id for ri in r.items if ri.dieline_set_id}
        for ri in r.items:
            ds = ri.dieline_set
            if ds is None:
                continue
            olds = dielines.set_layouts(db, ds, live=False)
            if not olds or any(lay.status != "stopped" for lay in olds):
                continue  # 칼선을 쓰는 판이 아직 있음
            items = {ll.item_id for lay in olds for ll in lay.lines}
            new = next(
                (
                    lay
                    for lay in current
                    if lay.status != "stopped"
                    and items & {ll.item_id for ll in lay.lines}
                    and dielines.ensure(db, lay).set_id not in have
                ),
                None,
            )
            if new is None:
                continue
            ri.dieline_set = dielines.ensure(db, new).set  # 견적 판을 다시 짠 칼선으로 (1단계)
            have.add(ri.dieline_set.id)
            if new.request_id is None:
                new.request_id = r.id
    db.flush()


def _solo_of(lay: Layout) -> tuple[int, int] | None:
    """제품 하나만 든 판 구성의 (제품, 조). 같은 판 구성품·부속품은 빼고 본다."""
    if lay.status == "stopped":
        return None
    main = [ll for ll in lay.lines if not ll.is_accessory and ll.allocation_ratio != 0]
    return (main[0].item_id, main[0].up) if len(main) == 1 else None


def quote_plates(q: Quote) -> list[tuple[Layout | None, list[QuoteLine]]]:
    """② 판 먼저 보기 (12/24): 견적 줄을 판마다 묶는다 (처음 나온 순서). 판이 없으면 줄마다."""
    out: list[tuple[Layout | None, list[QuoteLine]]] = []
    at: dict[int, int] = {}
    for ln in q.lines:
        if ln.layout is None:
            out.append((None, [ln]))
        elif ln.layout.id in at:
            out[at[ln.layout.id]][1].append(ln)
        else:
            at[ln.layout.id] = len(out)
            out.append((ln.layout, [ln]))
    return out


def plate_summary(db: Session, lay: Layout) -> list[str]:
    """판 사양 한 줄 요약: 원지·원단, 시트 규격, 인쇄, 코팅·후가공, 판 공정 수."""
    parts: list[str] = []
    for item_id in (lay.sheet_item_id, lay.liner_item_id):
        it = db.get(Item, item_id) if item_id else None
        if it is not None:
            parts.append(it.name)
    if lay.sheet_length and lay.sheet_width:
        parts.append(f"시트 {lay.sheet_length}×{lay.sheet_width}")
    if lay.print_method:
        colors = f"앞 {lay.front_colors or 0} / 뒤 {lay.back_colors or 0}"
        parts.append(f"{md_rules.PRINT_METHOD.get(lay.print_method, lay.print_method)} {colors}")
    if lay.coating:
        parts.append(f"코팅 {lay.coating}")
    if lay.finishes:
        parts.append(f"후가공 {lay.finishes}")
    steps = md.plate_routing_lines(db, lay.id)
    parts.append(f"판 공정 {len(steps)}개")
    return parts


def quote_plate_editable(q: Quote, lay: Layout | None) -> bool:
    """이 견적에서 고칠 수 있는 판 (12/25 판 대장 3단계): 이 견적의 견적 판, 작성 중, 목형 발주 전.
    확정 판·다른 곳의 판은 [이 견적에서 새 판]으로 복사해 고친다."""
    return (
        lay is not None and lay.quote_id == q.id and lay.status == "draft" and lay.locked_at is None
    )


def check_quote_plate(q: Quote, lay: Layout) -> None:
    if lay.customer_id != q.customer_id:
        raise BusinessError(f"{lay.code}은(는) 다른 고객의 판이에요.")
    if not quote_plate_editable(q, lay):
        raise BusinessError(
            f"{lay.name} ({lay.code})은(는) 이 견적에서 고칠 수 없는 판이에요.",
            "확정 판은 [이 견적에서 새 판]으로 복사해서 고쳐 주세요.",
        )


def _check_has_main(lay: Layout) -> None:
    if lay.lines and all(ll.is_accessory for ll in lay.lines):
        raise BusinessError(
            f"{lay.name}에 부속품만 남아요.", "본체 제품을 같이 앉히거나 부속품 표시를 풀어 주세요."
        )


def rederive_plate_lines(db: Session, q: Quote, lay: Layout) -> None:
    """판의 조·부속품·사양이 바뀌면 그 판의 견적 줄을 다시 (배부 비율·시트·판 수)."""
    lines = [ln for ln in q.lines if ln.layout_id == lay.id]
    for ln in lines:
        for k, v in _derived(db, ln.item, lay).items():
            setattr(ln, k, v)
    db.flush()
    for ln in lines:
        recalc_line(db, q, ln)


def _stop_unused_quote_plates(db: Session, q: Quote) -> None:
    """더는 쓰지 않는 이 견적의 견적 판은 중지한다. 의뢰 때 만든 독판은 그 제품이 그대로 독판·
    같은 조면 둔다."""
    db.flush()
    used = {ln.layout_id for ln in q.lines}
    solo = {(ln.item_id, ln.up) for ln in q.lines if ln.layout_id is None}
    for lay in quote_layouts(db, q):
        keep = lay.request_id is not None and _solo_of(lay) in solo
        if lay.id not in used and not keep and not md.plate_users(db, lay.id):
            lay.status = "stopped"
    db.flush()


def _plate_kept(db: Session, q: Quote, lay: Layout) -> bool:
    """실주·만료 견적의 판이라도 두는 판: 목형 발주로 잠김, 목형·판 연결, 다른 견적·발주서·Job이
    씀, 진행 중인 목형 의뢰, 이 견적의 견적품이 아닌 제품의 기준 판."""
    if lay.locked_at is not None:
        return True
    if db.scalar(select(LayoutTool.id).where(LayoutTool.layout_id == lay.id).limit(1)):
        return True
    if md.plate_used(db, lay, q.id):
        return True
    from app.domain.sales import request as req_svc

    if req_svc.active_die_request_of(db, lay.id) is not None:  # 판의 칼선이 진행 중 칼선 의뢰에
        return True
    mine = {ln.item_id for ln in q.lines if ln.item.status == "quote"}
    return any(u.id not in mine for u in md.plate_users(db, lay.id))


def release_quote_plates(db: Session, q: Quote, why: str) -> list[Layout]:
    """실주·만료 견적의 견적 판을 중지한다 (12/24 판 대장 확인 5, 12/25 개발). 목형·판을 발주했거나
    다른 곳에서 쓰는 판은 둔다. 견적을 다시 작성하거나 발주서로 바꾸면 되살린다."""
    stopped = []
    for lay in quote_layouts(db, q):
        if _plate_kept(db, q, lay):
            continue
        lay.status = "stopped"
        stopped.append(lay)
        audit.record(db, "stop", "layout", lay.id, summary=f"{lay.code} (견적 {q.code} {why})")
    db.flush()
    return stopped


def revive_quote_plates(db: Session, q: Quote) -> list[Layout]:
    """실주·만료로 멈춘 이 견적의 견적 판 중 견적 줄이 쓰는 판을 되살린다 (확정한 판은 확정으로)."""
    used = {ln.layout_id for ln in q.lines}
    revived = []
    for lay in db.scalars(
        select(Layout).where(Layout.quote_id == q.id, Layout.status == "stopped")
    ):
        if lay.id not in used:
            continue
        lay.status = "confirmed" if lay.confirmed_at else "draft"
        revived.append(lay)
        audit.record(db, "revive", "layout", lay.id, summary=f"{lay.code} (견적 {q.code} 다시 씀)")
    if revived:
        db.flush()
    return revived


def stop_expired_quote_plates(db: Session, today: date | None = None) -> int:
    """매일: 유효 기한이 지나고 설정한 날수(sales.quote_plate_stop_days)가 지난 작성·제출 견적의
    견적 판을 중지한다. 중지한 판 수를 돌려준다."""
    today = today or clock.today()
    limit = today - timedelta(days=setting.get(db, setting.QUOTE_PLATE_STOP_DAYS))
    quotes = db.scalars(
        select(Quote).where(
            Quote.status.in_(("draft", "sent")),
            Quote.valid_until.is_not(None),
            Quote.valid_until < limit,
            Quote.id.in_(
                select(Layout.quote_id).where(
                    Layout.quote_id.is_not(None), Layout.status != "stopped"
                )
            ),
        )
    )
    return sum(len(release_quote_plates(db, q, "유효 기한 지남")) for q in quotes)


def _after_plates(db: Session, q: Quote, *lays: Layout | None, action: str, summary: str) -> None:
    for lay in lays:
        if lay is not None and lay.status != "stopped":
            rederive_plate_lines(db, q, lay)
    _stop_unused_quote_plates(db, q)
    refresh_prep(db, q)
    audit.record(db, action, "quote", q.id, summary=f"{q.code} {summary}")
    link_quote_layouts(db, q)


def _same_sheet_followers(db: Session, q: Quote, item: Item, lay: Layout | None) -> list[Any]:
    """제품을 옮길 때 같이 가는 판 줄: 그 판에 앉은 같은 판 구성품(속지 등) 중 견적 줄이 아닌 것."""
    if lay is None:
        return []
    kids = {b.child_item_id for b in md.components(db, item.id) if b.supply == "same_sheet"}
    in_quote = {ln.item_id for ln in q.lines}
    return [ll for ll in lay.lines if ll.item_id in kids and ll.item_id not in in_quote]


def move_quote_line(
    db: Session, q: Quote, line: QuoteLine, target: Layout | None, up: int | None = None
) -> Layout:
    """② [판 옮기기] (12/25): 견적 줄의 제품을 이 견적의 다른 견적 판으로, target이 없으면 지금 판
    사양을 이어받은 새 독판(견적 판)으로. 옮겨 가는 판이 이 견적의 견적 판이면 거기서 뺀다.
    정식 제품의 기준 판은 그대로 둔다 (견적 판은 이 견적에서만, 발주서 1차 확정 때 정리)."""
    _quote_editable(q)
    item, old = line.item, line.layout
    if not md.needs_plate(item.category, md.snapshot(item)):
        raise BusinessError(f"{item.name}은(는) 구매 품목이라 판이 없어요.")
    if target is not None:
        check_quote_plate(q, target)
        if old is not None and target.id == old.id:
            return target
        if layout_line_of(target, item.id) is not None:
            raise BusinessError(f"{item.name}은(는) 이미 {target.name}에 앉아 있어요.")
    ll_old = layout_line_of(old, item.id)
    seat_up: int = up or (ll_old.up if ll_old else line.up) or 1
    accessory = bool(ll_old and ll_old.is_accessory)
    followers = [(ll.item_id, ll.up) for ll in _same_sheet_followers(db, q, item, old)]
    base_before = db.get(Layout, item.base_layout_id) if item.base_layout_id else None
    if quote_plate_editable(q, old):
        assert old is not None
        for ll in [ll_old, *_same_sheet_followers(db, q, item, old)]:
            if ll is not None:
                md.remove_layout_line(db, old, ll)
        _check_has_main(old)
    if target is None:
        target = md.new_plate(db, item, quote=(q.id, q.code), copy_from=old)
        if seat_up != 1:
            md.update_layout_line(db, target, target.lines[0], seat_up)
        if base_before is not None and not quote_plate_editable(q, base_before):
            item.base_layout_id = base_before.id  # 정식 제품의 기준 판은 그대로
    else:
        md.add_layout_line(db, target, item.id, seat_up)
    nl = layout_line_of(target, item.id)
    nl.is_accessory = accessory and len(target.lines) > 1  # 혼자 앉은 독판이면 본체
    for child_id, child_up in followers:
        if layout_line_of(target, child_id) is None:
            md.add_layout_line(db, target, child_id, child_up, check_fit=False)
    md.recalc_layout(db, target)
    _check_has_main(target)
    if base_before is not None and quote_plate_editable(q, base_before):
        md.adopt_plate(db, item, target)  # 견적품·견적 판 제품은 기준 판도 따라간다
    line.layout = target
    db.flush()
    _after_plates(db, q, old, target, action="move_line", summary=f"{item.name} → 판 {target.code}")
    return target


def seat_quote_item(db: Session, q: Quote, lay: Layout, item_id: int, up: int = 1) -> QuoteLine:
    """② 판 카드의 [제품 앉히기 › 기존 제품] (12/25): 이 고객의 제품을 이 견적 판에 앉힌다.
    견적에 이미 있는 제품이면 판 옮기기."""
    _quote_editable(q)
    check_quote_plate(q, lay)
    line = next((ln for ln in q.lines if ln.item_id == item_id), None)
    if line is not None:
        move_quote_line(db, q, line, lay, up)
        return line
    item = _product(db, item_id, q.customer_id)
    if up < 1:
        raise BusinessError("조는 1 이상이어야 해요.")
    ll = layout_line_of(lay, item.id)
    if ll is None:
        md.add_layout_line(db, lay, item.id, up)
    elif ll.up != up:  # 판에는 있고 견적 줄만 뺐던 제품
        md.update_layout_line(db, lay, ll, up)
    md.adopt_plate(db, item, lay)
    line = add_quote_line(db, q, item.id, lay.id)
    _after_plates(db, q, lay, action="seat", summary=f"{item.name} → 판 {lay.code} {up}조")
    return line


# ------------------------------------------------ 견적 ②의 구성품·부속품 (12/24 D)


def quote_components(db: Session, q: Quote) -> dict[int, list[ProductComponent]]:
    """견적 줄 id → 그 제품의 구성품·부속품."""
    return {ln.id: _components(db, ln.item_id) for ln in q.lines}


def _component_line(q: Quote, line: QuoteLine) -> None:
    _quote_editable(q)
    if line.quote_id != q.id:
        raise NotFoundError("견적 줄을 찾을 수 없어요.")
    if line.item.status != "quote":
        raise BusinessError(
            f"{line.item.name}은(는) 기준정보 제품이에요.", "구성품은 품목 화면에서 고쳐요."
        )


def _refresh_component_cost(db: Session, q: Quote, line: QuoteLine) -> None:
    line.component_unit_cost = component_unit_cost(db, line.item)
    db.flush()
    recalc_line(db, q, line)


def add_quote_component(
    db: Session,
    q: Quote,
    line: QuoteLine,
    child_item_id: int,
    qty: Decimal,
    packing: str = "input",
    input_process_code: str | None = None,
) -> ProductComponent:
    """견적 제품(견적품)에 구성품·부속품을 붙인다. 구매 부속품이면 구성비가 단가에 들어간다."""
    _component_line(q, line)
    comp = md.add_component(
        db,
        line.item,
        {
            "child_item_id": child_item_id,
            "qty": qty,
            "packing": packing,
            "input_process_code": input_process_code,
        },
    )
    _refresh_component_cost(db, q, line)
    return comp


def create_quote_component(
    db: Session,
    q: Quote,
    line: QuoteLine,
    values: dict[str, Any],
    qty: Decimal,
    packing: str = "input",
    input_process_code: str | None = None,
    *,
    same_plate: bool,
    up: int = 1,
) -> Item:
    """② [구성품 넣기 › 새 제작 구성품] (12/28): 패드·속지를 견적품(임시 코드)으로 만들어 붙인다.
    같은 판 = 제품의 견적 판에 조 수만큼 앉힌다 (판 사양·판 공정은 그 판 것).
    새 판 = 넣은 판 정보로 독판을 만든다 (판 공정은 사양으로). 원가는 별도 생산 몫으로 더한다."""
    _component_line(q, line)
    plate = plate_of(line) if same_plate else None
    if same_plate:
        if plate is None:
            raise BusinessError("제품의 판이 없어요. 새 판으로 만들어 주세요.")
        check_quote_plate(q, plate)
    child = md.create_item(
        db,
        "I",
        values | {"customer_id": q.customer_id, "procurement": "make"},
        allow_duplicate=True,
        quote_code=q.code,
        quote_id=q.id,
        plate=plate,
        up=up,
    )
    add_quote_component(db, q, line, child.id, qty, packing, input_process_code)
    if plate is not None:
        rederive_plate_lines(db, q, plate)  # 제품 배부 비율에 구성품 몫
    return child


def remove_quote_component(db: Session, q: Quote, line: QuoteLine, comp_id: int) -> None:
    _component_line(q, line)
    comp = db.get(ProductComponent, comp_id)
    if comp is None or comp.parent_item_id != line.item_id:
        raise NotFoundError("구성품을 찾을 수 없어요.")
    child = comp.child
    md.delete_component(db, comp)
    db.flush()
    if child.status == "quote":  # 이 견적에서 만든 구성품 (12/28): 판에서 내리고 쓰지 않는다
        _drop_quote_component(db, q, child)
    _refresh_component_cost(db, q, line)


def _drop_quote_component(db: Session, q: Quote, child: Item) -> None:
    if db.scalar(select(ProductComponent.id).where(ProductComponent.child_item_id == child.id)):
        return  # 다른 제품에도 붙어 있으면 둔다
    plates = {
        lay for lay in quote_layouts(db, q) if any(ll.item_id == child.id for ll in lay.lines)
    }
    for lay in plates:
        lay.lines[:] = [ll for ll in lay.lines if ll.item_id != child.id]
        if not lay.lines:
            lay.status = "stopped"
        db.flush()
        md.recalc_layout(db, lay)  # 총 조·배부 비율 (12/28)
    child.base_layout_id = None
    child.is_active = False
    audit.record(db, "deactivate", "item", child.id, summary=f"{child.code} 구성품에서 뺌")
    db.flush()
    for lay in plates:
        if lay.status != "stopped":
            rederive_plate_lines(db, q, lay)


def load_plate(db: Session, q: Quote, lay: Layout) -> list[QuoteLine]:
    """② [+ 기존 판 불러오기] (12/25): 이 고객의 판에 앉은 제품을 그 판 그대로 견적 줄로 넣는다
    (재발주·같은 합판 재견적). 같은 판 구성품(속지 등)은 본체 몫이라 줄로 넣지 않는다."""
    _quote_editable(q)
    if lay.customer_id != q.customer_id:
        raise BusinessError(f"{lay.code}은(는) 다른 고객의 판이에요.")
    if lay.status == "stopped":
        raise BusinessError(f"{lay.code}은(는) 중지된 판이에요.")
    in_quote = {ln.item_id for ln in q.lines}
    kids = md.layout_components(db, {ll.item_id for ll in lay.lines})
    added = [
        add_quote_line(db, q, ll.item_id, lay.id)
        for ll in sorted(lay.lines, key=lambda x: x.seq)
        if ll.item_id not in in_quote
        and ll.item_id not in kids
        and ll.item.is_active
        and ll.item.status != "quote"
    ]
    if not added:
        raise BusinessError(f"{lay.name}의 제품은 이미 이 견적에 있어요.")
    _after_plates(db, q, lay, action="load_plate", summary=f"판 {lay.code} 불러오기")
    return added


def copy_plate_for_quote(db: Session, q: Quote, lay: Layout) -> Layout:
    """② 확정 판의 [이 견적에서 새 판] (12/25): 판을 견적 판으로 복사하고 이 견적의 그 판 줄을
    새 판으로 옮긴다. 확정 판과 제품의 기준 판은 그대로 (사양을
    바꾸면 발주서 1차 확정 때 정리)."""
    _quote_editable(q)
    if quote_plate_editable(q, lay):
        raise BusinessError("이미 이 견적에서 고칠 수 있는 판이에요.")
    lines = [ln for ln in q.lines if ln.layout_id == lay.id]
    if not lines:
        raise BusinessError("이 견적에서 쓰지 않는 판이에요.")
    new = md.copy_plate_to_quote(db, lay, (q.id, q.code))
    for ln in lines:
        ln.layout = new
    db.flush()
    _after_plates(db, q, new, action="copy_plate", summary=f"판 {lay.code} → 견적 판 {new.code}")
    return new


@dataclass
class ComposeRow:
    """② 판 카드의 제품 줄 한 줄: 조, 부속품, 수량 구간. 판 옮기기는 따로 (12/25)."""

    line_id: int
    up: int
    accessory: bool = False
    tiers: str | None = None


def compose_quote(db: Session, q: Quote, rows: list[ComposeRow]) -> None:
    """견적 단계 ② (12/15, 12/25 판 카드): 조·부속품·수량 구간을 한 번에 반영하고 계산한다.

    이 견적의 견적 판은 판의 조·부속품도 함께 고친다. 확정 판·다른 곳의 판은 판 값 그대로
    (고치려면 [이 견적에서 새 판]). 판이 없는 줄(구매품)은 줄의 조만."""
    _quote_editable(q)
    by_id = {ln.id: ln for ln in q.lines}
    touched: dict[int, Layout] = {}
    for r in rows:
        ln = by_id.get(r.line_id)
        if ln is None:
            raise NotFoundError("견적 줄을 찾을 수 없어요.")
        if r.up <= 0:
            raise BusinessError(f"{ln.item.name}: 조는 1 이상이어야 해요.")
        lay = ln.layout
        if lay is None:
            ln.up = r.up
            continue
        ll = layout_line_of(lay, ln.item_id)
        if not quote_plate_editable(q, lay) or ll is None:
            continue
        if ll.up != r.up:
            md.update_layout_line(db, lay, ll, r.up)
            touched[lay.id] = lay
        if ll.is_accessory != r.accessory:
            md.keep_layout_origin(lay)
            ll.is_accessory = r.accessory
            md.recalc_layout(db, lay)
            touched[lay.id] = lay
    for lay in touched.values():
        _check_has_main(lay)
        for ln in q.lines:
            if ln.layout_id == lay.id:
                for k, v in _derived(db, ln.item, lay).items():
                    setattr(ln, k, v)
    db.flush()
    for r in rows:
        ln = by_id[r.line_id]
        if r.tiers and r.tiers.strip():
            try:
                qtys = quote_calc.parse_tiers(r.tiers)
            except ValueError as e:
                raise BusinessError(f"{ln.item.name}: {e}") from e
            if qtys != [t.qty for t in ln.tiers]:
                set_tiers(db, q, ln, r.tiers)
                continue
        recalc_line(db, q, ln)
    db.flush()
    _stop_unused_quote_plates(db, q)
    refresh_prep(db, q)
    audit.record(db, "compose", "quote", q.id, summary=f"{q.code} 제품·판 구성 반영")
    link_quote_layouts(db, q)


LINE_EDITABLE = (
    "up",
    "allocation_ratio",
    "sheet_price",
    "liner_price",
    "spare_sheets",
    "plates",
    "plate_price",
    "component_unit_cost",
    "design_id",
    "note",
)


def update_quote_line(
    db: Session, q: Quote, line: QuoteLine, values: dict[str, Any], tiers: str | None = None
) -> QuoteLine:
    _quote_editable(q)
    for k in LINE_EDITABLE:
        if k in values and values[k] is not None:
            setattr(line, k, values[k])
    if line.up <= 0:
        raise BusinessError("조는 1 이상이어야 해요.")
    ll = layout_line_of(line.layout, line.item_id)
    accessory = ll is not None and ll.is_accessory
    if not (Decimal(0) <= line.allocation_ratio <= Decimal(1)) or (
        line.allocation_ratio == 0 and not accessory
    ):
        raise BusinessError("배부 비율은 0% 초과 100% 이하여야 해요.")
    if line.design_id:
        d = _get(db, Design, line.design_id, "디자인")
        if d.item_id != line.item_id:
            raise BusinessError("다른 품목의 디자인이에요.")
    db.flush()
    if tiers:
        set_tiers(db, q, line, tiers)
    else:
        recalc_line(db, q, line)
    return line


def delete_quote_line(db: Session, q: Quote, line: QuoteLine) -> None:
    _quote_editable(q)
    q.lines.remove(line)
    db.flush()


def set_tiers(db: Session, q: Quote, line: QuoteLine, text: str) -> None:
    try:
        qtys = quote_calc.parse_tiers(text)
    except ValueError as e:
        raise BusinessError(str(e)) from e
    keep = {t.qty: t for t in line.tiers}
    line.tiers[:] = [keep.get(n) or QuoteTier(qty=n) for n in qtys]
    db.flush()
    recalc_line(db, q, line)


def quote_input(db: Session, q: Quote, line: QuoteLine, qty: int) -> quote_calc.QuoteInput:
    rc = routing_cost(db, line.item_id, line.layout_id)
    return quote_calc.QuoteInput(
        colors=colors_of(plate_of(line)),
        sheet_area=sheet_area_m2(line.size),
        qty=qty,
        up=line.up,
        yield_=rc.yield_,
        spare_sheets=line.spare_sheets,
        sheet_price=line.sheet_price,
        liner_price=line.liner_price,
        allocation_ratio=line.allocation_ratio,
        plates=line.plates,
        plate_price=line.plate_price,
        processes=rc.processes,
        component_unit_cost=line.component_unit_cost + made_component_unit_cost(db, line, qty),
        prep_cost_included=line.prep_cost if line.prep_billing == "included" else Decimal(0),
        margin_rate=q.margin_rate,
    )


def made_component_unit_cost(db: Session, line: Any, qty: int) -> Decimal:
    """따로 찍는(별도 생산) 구성품의 제품 1EA당 원가 (12/28): 구성품 판으로 제품 수량 × 개수만큼
    만드는 원가(마진 없이)를 제품 수량으로 나눈다. 같은 판 구성품은 판 배부 몫, 구매는 구성비."""
    total = Decimal(0)
    for b in _components(db, line.item_id):
        child = b.child
        if b.supply != "make" or child.plate is None or qty <= 0:
            continue
        need = int((Decimal(qty) * b.qty).to_integral_value(rounding="ROUND_CEILING"))
        if need <= 0:
            continue
        d = _derived(db, child, child.plate)
        rc = routing_cost(db, child.id, child.base_layout_id)
        r = quote_calc.estimate(
            quote_calc.QuoteInput(
                colors=colors_of(child.plate),
                sheet_area=sheet_area_m2(child.plate.size),
                qty=need,
                up=d["up"],
                yield_=rc.yield_,
                spare_sheets=line.spare_sheets,
                sheet_price=d["sheet_price"],
                liner_price=d["liner_price"],
                allocation_ratio=d["allocation_ratio"],
                plates=d["plates"],
                plate_price=d["plate_price"],
                processes=rc.processes,
                component_unit_cost=d["component_unit_cost"],
            )
        )
        total += r.cost
    return (total / qty).quantize(Decimal("0.0001")) if total else Decimal(0)


def apply_sheet_option(
    db: Session, q: Quote, line: QuoteLine, which: str, partner_id: int
) -> md.PriceOption:
    """견적 줄의 시트(sheet)·합지 원단(liner) 단가를 공급사 후보 중 하나로 바꾸고 다시 계산."""
    _quote_editable(q)
    item = line.sheet_item if which == "sheet" else line.liner_item if which == "liner" else None
    options = md.sheet_price_options(db, item, line.size_of(which))
    opt = next((o for o in options if o.partner.id == partner_id), None)
    if item is None or opt is None:
        raise BusinessError("고른 공급사 단가를 찾지 못했어요. 화면을 새로 고쳐 주세요.")
    setattr(line, f"{which}_price", opt.per_sheet.quantize(Decimal("0.0001")))
    db.flush()
    recalc_line(db, q, line)
    audit.record(
        db,
        "sheet_price",
        "quote",
        q.id,
        summary=f"{q.code} {line.item.code} {item.code} {line.size_of(which).text} 단가 "
        f"{opt.partner.name} {opt.per_sheet:,.1f}원/매",
    )
    return opt


def recalc_line(db: Session, q: Quote, line: QuoteLine) -> None:
    for t in line.tiers:
        r = quote_calc.estimate(quote_input(db, q, line, t.qty))
        t.sheets = r.sheets
        t.material_cost, t.plate_cost, t.process_cost = r.material, r.plate, r.process
        t.raw_material_cost = r.raw_material
        t.component_cost, t.prep_cost, t.total_cost = r.component, r.prep, r.cost
        t.unit_cost, t.unit_price, t.amount = r.unit_cost, r.unit_price, r.amount
        if t.price_override is not None:
            t.amount = t.price_override * t.qty
    db.flush()


def set_tier_price(db: Session, q: Quote, tier: QuoteTier, price: Decimal | None) -> None:
    """영업이 단가를 조정한다 (비우면 산출 단가로 되돌림)."""
    _quote_editable(q)
    if price is not None and price < 0:
        raise BusinessError("단가는 0 이상이어야 해요.")
    tier.price_override = price
    tier.amount = (price if price is not None else tier.unit_price) * tier.qty
    db.flush()


def tier_price(t: QuoteTier | QuoteOptionTier) -> Decimal:
    return t.price_override if t.price_override is not None else t.unit_price


def quote_detail(db: Session, q: Quote, line: QuoteLine, qty: int) -> quote_calc.QuoteResult:
    """화면 '산출 근거' 펼치기: 공정별 금액까지."""
    return quote_calc.estimate(quote_input(db, q, line, qty))


def quote_warnings(db: Session, q: Quote) -> list[str]:
    from app.domain.sales import review  # review가 이 모듈에 훅을 등록한다 (순환 import 피함)

    out: list[str] = []
    for ln in q.lines:
        rv = review.latest(db, quote_line=ln)
        if rv is not None and rv.status == "requested":
            out.append(f"{ln.item.code}: 디자인 검토 중이에요 (제출은 돼요)")
        elif rv is not None and rv.result == "no":
            out.append(
                f"{ln.item.code}: 디자인 검토 결과 불가예요. 사양을 바꿔 다시 요청해 주세요."
            )
        if q.status == "draft" and (why := stale_reasons(ln)):
            out.append(f"{ln.item.code}: 다시 산출해 주세요 ({', '.join(why)})")
        elif q.status == "sent" and (why := stale_reasons(ln)):  # 함께 진행 (12/16, 2)
            out.append(
                f"{ln.item.code}: 제출 뒤 기준이 바뀌었어요 ({', '.join(why)}). "
                "'다시 작성' → 다시 산출 → 제출하면 새 차수로 나가요."
            )
        rc = routing_cost(db, ln.item_id, ln.layout_id)
        if rc.missing_rates:
            out.append(
                f"{ln.item.code}: 공정단가표에 없는 공정 {', '.join(rc.missing_rates)} (0원)"
            )
        for which, item_id, price, size in (
            ("시트", ln.sheet_item_id, ln.sheet_price, ln.size),
            ("합지 원단", ln.liner_item_id, ln.liner_price, ln.liner_size),
        ):
            if price != 0 or (which == "합지 원단" and not item_id):
                continue
            sheet = db.get(Item, item_id) if item_id else None
            now = sheet_unit_price(db, sheet, size)
            why = (
                f"지금 단가는 {now:,.1f}원/매예요. '다시 산출'을 눌러 주세요."
                if now > 0
                else md.sheet_price_missing(db, sheet, size)
            )
            out.append(f"{ln.item.code}: {which} 단가가 0원이에요. {why}")
        if not rc.processes and not rc.missing_rates:
            out.append(f"{ln.item.code}: 공정이 없어 공정비가 0원이에요.")
    return out


def quote_items(q: Quote) -> list[Item]:
    """이 견적의 견적품 (임시 코드, 12/15 3.9). 12/29부터 견적 박스도."""
    items = [ln.item for ln in q.lines] + [b.item for b in q.boxes]
    return list({it.id: it for it in items if it.status == "quote"}.values())


def quote_component_items(db: Session, q: Quote) -> list[Item]:
    """견적품에 붙인 견적품 구성품 (12/28): 견적 ②에서 새로 만든 패드·속지 (임시 코드)."""
    out: list[Item] = []
    for it in quote_items(q):
        out += [b.child for b in _components(db, it.id) if b.child.status == "quote"]
    return out


def _set_quote_items_active(db: Session, q: Quote, active: bool) -> None:
    for it in [*quote_items(q), *quote_component_items(db, q)]:
        if it.is_active != active:
            it.is_active = active
            audit.record(db, "activate" if active else "deactivate", "item", it.id, summary=it.code)


def transition_quote(
    db: Session, q: Quote, action: str, reason: str | None = None, *, lost_kind: str | None = None
) -> None:
    reason = (reason or "").strip() or None
    match action:
        case "send":
            _quote_editable(q)
            # 견적 안 (12/29 2단계): 제안하는 안이 하나 이상. 옛 견적 줄은 2-3까지
            offered = [o for o in q.options if not o.excluded and o.boxes]
            if not offered and (not q.lines or not any(ln.tiers for ln in q.lines)):
                raise BusinessError("견적 안(또는 품목)과 수량 구간을 넣은 뒤 제출해 주세요.")
            q.status = "sent"
            v = save_quote_version(db, q)
            reason = f"{v.ver_no}차"
        case "lost":
            if q.status not in ("draft", "sent", "confirmed"):
                raise BusinessError("작성·제출·확정 상태 견적만 실주로 바꿀 수 있어요.")
            if lost_kind not in rules.LOST_KIND:
                raise BusinessError("실주 사유 구분을 골라 주세요.", "가격·납기·사양·기타 중 하나")
            if lost_kind == "etc" and not reason:
                raise BusinessError("기타를 고르면 실주 사유를 적어 주세요.")
            q.status, q.lost_kind, q.lost_reason = "lost", lost_kind, reason
            reason = rules.lost_text(lost_kind, reason)
            _set_quote_items_active(db, q, False)  # 견적품은 사용 안 함 (3.9 R6, 지우지 않음)
            release_quote_plates(db, q, "실주")  # 견적 판 정리 (12/25 판 대장 4단계)
            _tell_lost_designs(db, q, reason)
        case "reopen":
            if q.status not in ("sent", "confirmed", "lost"):
                raise BusinessError("제출·확정·실주 상태 견적만 다시 작성할 수 있어요.")
            if q.status == "lost":
                _set_quote_items_active(db, q, True)
            if q.status == "confirmed":  # 확정 풀기 (12/29): 고른 안·확정 단가를 지운다
                from app.domain.sales import quote_sheet

                quote_sheet.unconfirm(q)
            q.status = "draft"
            revive_quote_plates(db, q)
        case _:
            raise NotFoundError("없는 동작이에요.")
    audit.record(db, action, "quote", q.id, summary=f"{q.code} {reason or ''}".strip())


# ------------------------------------------- 견적·디자인 함께 진행 (12/16): 서로 알리기


def designs_of_quote(db: Session, q: Quote) -> list[Design]:
    """이 견적에서 나온 디자인 작업 (의뢰 → 디자인 작업, 또는 견적 줄에 연결)."""
    line_ids = [ln.id for ln in q.lines]
    return list(
        db.scalars(
            select(Design)
            .outerjoin(DesignRequestItem, DesignRequestItem.id == Design.request_item_id)
            .outerjoin(DesignRequest, DesignRequest.id == DesignRequestItem.request_id)
            .where(
                or_(
                    DesignRequest.quote_id == q.id,
                    Design.quote_line_id.in_(line_ids) if line_ids else false(),
                )
            )
            .order_by(Design.id)
        ).unique()
    )


def quote_of_design(db: Session, d: Design) -> Quote | None:
    """디자인 작업이 나온 견적 (의뢰를 거쳤거나 견적 줄에 연결)."""
    if d.request_item_id:
        ri = db.get(DesignRequestItem, d.request_item_id)
        req = db.get(DesignRequest, ri.request_id) if ri else None
        if req is not None and req.quote_id:
            return db.get(Quote, req.quote_id)
    if d.quote_line_id:
        ln = db.get(QuoteLine, d.quote_line_id)
        return db.get(Quote, ln.quote_id) if ln else None
    return None


def quote_design_status(db: Session, q: Quote) -> list[tuple[Design, str]]:
    """견적 머리에 보일 디자인 상태 (1): 중지 빼고 디자인 작업마다 상태."""
    return [
        (d, rules.DESIGN_STATUS[d.status]) for d in designs_of_quote(db, q) if d.status != "stopped"
    ]


def print_unsettled(db: Session, q: Quote) -> bool:
    """견적서 단서 (3): 인쇄 품목 중 디자인 확정(인쇄 사양 확정) 전인 것이 있으면 True.
    견적 안 (12/29): 디자인은 발주서 뒤라, 인쇄하는 안이 있으면 늘 True."""
    if any(o.print_method in PRINTED for o in q.options if not o.excluded):
        return True
    open_items = {
        d.item_id for d in designs_of_quote(db, q) if d.status not in ("fixed", "stopped")
    }
    return any(
        (plate := plate_of(ln)) is not None
        and needs_design(plate)
        and (plate.print_confirmed_at is None or ln.item_id in open_items)
        for ln in q.lines
    )


def _tell_quotes_print_changed(db: Session, d: Design, before: dict[str, Any]) -> None:
    """디자인 확정으로 인쇄 사양이 바뀌면 (2): 그 품목이 든 작성·제출 견적의 영업에게 알린다.
    견적 줄은 stale_reasons로 '다시 산출'이 뜬다. 제출한 견적은 다시 작성해 새 차수로 낸다."""
    changed = [
        f"{md.spec_label(f)} {before[f] if before[f] is not None else '-'} → "
        f"{getattr(d, f) if getattr(d, f) is not None else '-'}"
        for f in md_rules.PRINT_FIELDS
        if before[f] != getattr(d, f)
    ]
    quotes = db.scalars(
        select(Quote)
        .join(QuoteLine, QuoteLine.quote_id == Quote.id)
        .where(QuoteLine.item_id == d.item_id, Quote.status.in_(("draft", "sent")))
        .order_by(Quote.id)
    ).unique()
    for q in quotes:
        how = (
            "'다시 작성' → 다시 산출 → 제출하면 새 차수로 나가요."
            if q.status == "sent"
            else "다시 산출해 주세요."
        )
        text = (
            f"디자인 {d.code} 확정으로 {d.item.code} 인쇄 사양이 바뀌었어요 ({', '.join(changed)})"
        )
        activity.add(db, q, f"{text}. {how}", kind="status")
        users = [u for u in (q.created_by,) if u]
        if users:
            notify.notify(
                db,
                "quote.spec_changed",
                f"견적 {q.code}: {d.item.code} 인쇄 사양 바뀜",
                body=f"{', '.join(changed)}. {how}",
                link=f"/sales/quotes/{q.id}",
                entity="quote",
                entity_id=q.id,
                user_ids=users,
            )


def _tell_lost_designs(db: Session, q: Quote, reason: str | None) -> None:
    """견적 실주 (4): 진행 중 디자인 작업 담당에게 알리고 중지할지 정하게 한다.
    아직 접수 전 의뢰는 의뢰 화면의 '실주' 표시로 디자인부가 중지한다."""
    why = f" ({reason})" if reason else ""
    for d in designs_of_quote(db, q):
        if d.status in ("fixed", "stopped"):
            continue
        add_design_log(
            db, d, f"견적 {q.code} 실주{why}: 작업을 중지할지 정해 주세요", kind="status"
        )
        users = (
            [d.designer_id]
            if d.designer_id
            else users_with_permission(db, perm.DESIGN_EDIT, explicit=True)
        )
        if users:
            notify.notify(
                db,
                "design.quote_lost",
                f"견적 {q.code} 실주: 디자인 {d.code}",
                body="진행 중인 디자인 작업을 중지할지 정해 주세요.",
                link=f"/sales/designs/{d.id}",
                entity="design",
                entity_id=d.id,
                user_ids=users,
            )


# ---------------------------------------------------------------- 견적 차수 (v1.4 3.12)


def quote_snapshot(db: Session, q: Quote) -> dict[str, Any]:
    """고객에게 보낸 내용: 제품별 수량 구간 단가 (인서트·판비 포함 제품 단가 하나).
    박스에 넣는 패드는 박스 단가에 더하고 따로 적지 않는다 (12/31)."""
    from app.domain.sales import quote_sheet as qs  # 서로 부르는 모듈이라 여기서

    prices = {t.id: qs.bundle(db, q, o, ob, t).price for o, ob, t in _offered_tiers(q)}
    return {
        "valid_kind": q.valid_kind,
        "valid_until": q.valid_until.isoformat() if q.valid_until else None,
        "margin_rate": str(q.margin_rate),
        "lines": [
            {
                "item_id": ln.item_id,
                "item": ln.item.code,
                "name": ln.item.name,
                "spec_rev": ln.spec_rev,
                "prep_cost": str(ln.prep_cost) if ln.prep_billing == "separate" else "0",
                "prep": {k: str(v) for k, v in prep.fees(ln).items()},
                "prep_billing": ln.prep_billing,
                "tiers": [
                    {"qty": t.qty, "unit_price": str(tier_price(t)), "amount": str(t.amount)}
                    for t in ln.tiers
                ],
            }
            for ln in q.lines
        ],
        # 견적 안 (12/29 2단계): 제안한 안의 박스별 수량 구간 단가, 확정이면 고른 안·수량·단가
        "options": [
            {
                "name": o.name,
                "chosen": o.chosen,
                "boxes": [
                    {
                        "item_id": ob.item_id,
                        "item": ob.item.code,
                        "name": ob.item.name,
                        "up": ob.up,
                        "prep_cost": str(ob.prep_cost) if ob.prep_billing == "separate" else "0",
                        "prep_billing": ob.prep_billing,
                        "confirmed_qty": ob.confirmed_qty,
                        "confirmed_price": (
                            str(ob.confirmed_price) if ob.confirmed_price is not None else None
                        ),
                        "tiers": [
                            {
                                "qty": t.qty,
                                "unit_price": str(prices[t.id]),
                                "amount": str(prices[t.id] * t.qty),
                            }
                            for t in ob.tiers
                        ],
                    }
                    for ob in o.boxes
                    if not qs.inside(ob.item)
                ],
            }
            for o in q.options
            if not o.excluded and not qs.only_pads(o)
        ],
    }


def _offered_tiers(
    q: Quote,
) -> Iterator[tuple[QuoteOption, QuoteOptionBox, QuoteOptionTier]]:
    """고객에게 내는 안의 박스 × 수량 구간 (박스에 넣는 패드는 빼고)."""
    from app.domain.sales import quote_sheet as qs

    for o in q.options:
        if not o.excluded:
            for ob in o.boxes:
                if not qs.inside(ob.item):
                    yield from ((o, ob, t) for t in ob.tiers)


def save_quote_version(db: Session, q: Quote) -> QuoteVersion:
    no = (
        db.scalar(select(func.max(QuoteVersion.ver_no)).where(QuoteVersion.quote_id == q.id)) or 0
    ) + 1
    v = QuoteVersion(quote_id=q.id, ver_no=no, snapshot=quote_snapshot(db, q))
    db.add(v)
    db.flush()
    return v


def quote_versions(db: Session, quote_id: int) -> list[QuoteVersion]:
    return list(
        db.scalars(
            select(QuoteVersion)
            .where(QuoteVersion.quote_id == quote_id)
            .order_by(QuoteVersion.ver_no.desc())
        )
    )


@dataclass
class VersionDiff:
    option: str  # 안 이름 (옛 견적 줄이면 빈 글)
    item: str
    name: str
    qty: int
    then: Decimal | None  # 그 차수 단가 (없으면 새로 넣은 구간)
    now: Decimal | None  # 지금 단가 (없으면 뺀 구간)

    @property
    def changed(self) -> bool:
        return self.then != self.now


def compare_version(db: Session, q: Quote, v: QuoteVersion) -> list[VersionDiff]:
    """고객에게 보낸 차수와 지금 견적의 안·제품·수량 구간별 단가 비교 (12/31 안까지)."""

    def read(data: dict[str, Any]) -> dict[tuple[str, str, int], tuple[str, Decimal]]:
        groups = [("", data.get("lines", []))]
        groups += [(o["name"], o["boxes"]) for o in data.get("options", [])]
        return {
            (option, row["item"], t["qty"]): (row["name"], Decimal(t["unit_price"]))
            for option, rows in groups
            for row in rows
            for t in row["tiers"]
        }

    then, now = read(v.snapshot), read(quote_snapshot(db, q))
    return [
        VersionDiff(
            *k[:2],
            (now.get(k) or then[k])[0],
            k[2],
            then[k][1] if k in then else None,
            now[k][1] if k in now else None,
        )
        for k in sorted(set(then) | set(now))
    ]


# review.py가 등록: 견적 라인 → 발주서 라인 (디자인 검토를 이어 붙인다)
QUOTE_LINE_CONVERTED_HOOKS: list[Callable[[Session, QuoteLine, SalesOrderLine], None]] = []


def quote_to_order(db: Session, q: Quote, selections: dict[int, int]) -> SalesOrder:
    """견적 → 발주서 원클릭 전환 (13.3 ①). selections = {견적 줄 id: 수량 구간 id}.
    사양·판 구성·디자인·단가를 승계하고 구성품 속지를 붙인다."""
    if q.boxes:  # 견적 박스·안 (12/29 2단계): 발주서 전환은 3a에서 새로
        raise BusinessError(
            "이 견적의 발주서 전환은 다음 개발 단계에서 열려요.",
            "확정 견적 + 확정 칼선 + 납기로 발주서를 만들어요 (개발 3a).",
        )
    if q.status not in ("draft", "sent"):
        raise BusinessError("작성·제출 상태 견적만 발주서로 바꿀 수 있어요.")
    revive_quote_plates(db, q)  # 기한이 지나 멈춘 견적 판은 다시 쓴다
    if not selections:
        raise BusinessError("발주서할 품목의 수량 구간을 골라 주세요.")
    order = create_order(db, {"customer_id": q.customer_id, "quote_id": q.id})
    for ln in q.lines:
        tier_id = selections.get(ln.id)
        if tier_id is None:
            continue
        tier = next((t for t in ln.tiers if t.id == tier_id), None)
        if tier is None:
            raise BusinessError(f"{ln.item.code}의 수량 구간을 찾을 수 없어요.")
        top = add_order_line(
            db,
            order,
            {
                "item_id": ln.item_id,
                "qty": Decimal(tier.qty),
                "unit_price": tier_price(tier),
                # 독판 제품은 견적 줄이 아니라 의뢰에 판 구성이 붙는다 (12/16)
                "layout_id": ln.layout_id or request_layout_id(db, q, ln.item_id),
                "design_id": ln.design_id,
                "quote_tier_id": tier.id,
                # 준비비 (12/24): 견적에서 정한 금액·청구 방식을 그대로
                "prep": prep.fees(ln),
                "prep_billing": ln.prep_billing,
            },
        )
        for hook in QUOTE_LINE_CONVERTED_HOOKS:  # 디자인 검토 이어 붙이기 (3.5)
            hook(db, ln, top)
    q.status = "won"
    audit.record(db, "convert", "quote", q.id, summary=f"{q.code} → {order.code}")
    return order


# ================================================================ 디자인 PP01 (10.2)


def latest_design_id(db: Session, item_id: int) -> int | None:
    """발주서·견적 라인 디자인 기본값: 최신 컨펌 버전 (재주문이면 재컨펌 불필요, 7.2).
    컨펌된 버전이 없으면 진행 중인 최신 버전 (컨펌되면 그대로 쓸 수 있게)."""
    usable = db.scalar(
        select(Design.id)
        .where(Design.item_id == item_id, Design.status.in_(rules.DESIGN_USABLE))
        .order_by(Design.version.desc())
        .limit(1)
    )
    if usable is not None:
        return usable
    return db.scalar(
        select(Design.id)
        .where(Design.item_id == item_id, Design.status.in_(rules.DESIGN_OPEN))
        .order_by(Design.version.desc())
        .limit(1)
    )


MAX_DESIGN_VER = 99  # 앞·뒤 각 2자리


def create_design(
    db: Session,
    values: dict[str, Any],
    *,
    vendor_ver: int | None = None,
    edit_ver: int | None = None,
) -> Design:
    """디자인 의뢰. 품목코드가 먼저 있어야 한다 (번호 = 품목코드-Dnn-nn, 처음은 D01-00).
    업체 데이터 없이 사내에서 디자인해도 D01-00부터 (변경 검토 2.7).
    버전을 주지 않고 이미 버전이 있으면 가장 최근 버전의 내부 수정으로 연다."""
    item = _product(db, values.get("item_id"))
    if vendor_ver is None or edit_ver is None:
        last = db.scalar(
            select(Design).where(Design.item_id == item.id).order_by(Design.version.desc()).limit(1)
        )
        vendor_ver, edit_ver = next_design_ver(db, last, "internal") if last else (1, 0)
    if vendor_ver > MAX_DESIGN_VER or edit_ver > MAX_DESIGN_VER:
        raise BusinessError(f"디자인 버전은 앞·뒤 자리 모두 {MAX_DESIGN_VER}까지예요.")
    ver = (db.scalar(select(func.max(Design.version)).where(Design.item_id == item.id)) or 0) + 1
    d = Design(
        code=numbering.render(
            numbering.get_format(db, "design"),
            item_code=item.code,
            vendor=vendor_ver,
            edit=edit_ver,
        ),
        item_id=item.id,
        version=ver,
        vendor_ver=vendor_ver,
        edit_ver=edit_ver,
        status="received",
        source=values.get("source") or "inhouse",
        due_date=values.get("due_date"),
        quote_line_id=values.get("quote_line_id"),
        print_method=values.get("print_method") or item.print_method,
        front_colors=_pick(values, "front_colors", item.front_colors),
        front_spot=_pick(values, "front_spot", item.front_spot),
        back_colors=_pick(values, "back_colors", item.back_colors),
        back_spot=_pick(values, "back_spot", item.back_spot),
        spot_numbers=values.get("spot_numbers"),
        finishing=values.get("finishing"),
        change_summary=values.get("change_summary"),
        designer_id=values.get("designer_id"),
        design_fee=values.get("design_fee") or Decimal(0),
        fee_billing=values.get("fee_billing") or setting.get(db, setting.PREP_COST_BILLING),
        note=values.get("note"),
    )
    db.add(d)
    db.flush()
    audit.record(db, "create", "design", d.id, summary=d.code)
    add_design_log(db, d, f"디자인 작업 {d.ver_label} 열림", kind="status")
    return d


def can_work_quote(q: Quote, user_id: int | None, can_edit: bool, is_lead: bool) -> bool:
    """견적을 고치고 처리하는 사람 (12/31): 작성자와 영업리더. 다른 사람은 보기만."""
    return is_lead or (can_edit and q.created_by is not None and q.created_by == user_id)


def is_design_owner(d: Design, user_id: int | None, can_edit: bool) -> bool:
    """진행 기록은 지정된 담당자가 남긴다 (12/15). 담당이 없으면 디자인 작업 권한자."""
    if d.designer_id is not None:
        return d.designer_id == user_id
    return can_edit


def can_work_design(d: Design, user_id: int | None, can_edit: bool, is_lead: bool) -> bool:
    """디자인 작업 화면에서 고치고 기록할 수 있는 사람 (12/28): 지정된 담당자와 디자인리더.
    사양 저장·파일·디자인비·작업 시작·새 버전·중지·컨펌 기록·디자인 확정·진행 현황 모두.
    담당자가 없으면 디자인 작업 권한자 누구나. 다른 사람은 보기만."""
    if is_lead:
        return True
    return is_design_owner(d, user_id, can_edit)


def add_design_log(
    db: Session,
    d: Design,
    content: str,
    *,
    kind: str = "note",
    file: FileObject | None = None,
) -> activity.ActivityLog:
    """디자인 진행 현황 한 줄 (공통 진행 기록). 확정 뒤에도 남긴다(인쇄 뒤 고객 의견 등, 12/28),
    중지된 디자인에는 더하지 않는다."""
    if kind == "note" and d.status == "stopped":
        raise BusinessError(
            "중지된 디자인에는 기록을 더할 수 없어요.", "새 버전에서 기록해 주세요."
        )
    return activity.add(db, d, content, kind=kind, file=file)


def confirm_design(
    db: Session,
    d: Design,
    confirmed_by_name: str | None,
    *,
    file: FileObject | None = None,
    note: str | None = None,
) -> None:
    """고객 컨펌 (12/15): 컨펌자·일시·컨펌본 파일을 고정한다 (인쇄 사고 때 근거).
    회신을 기다리는 시안이 있으면 그 시안의 회신으로 남긴다 (포털 시안과 같은 흐름)."""
    name = (confirmed_by_name or "").strip()
    if not name:
        raise BusinessError("컨펌한 고객 담당자를 넣어 주세요.", "인쇄 사고 때 근거로 써요.")
    extra = f" · {note.strip()}" if note and note.strip() else ""
    if d.proofs and d.proofs[-1].result is None and d.status == "sent":
        reply_proof(db, d, "confirmed", replied_by=name)  # 로그도 거기서
        if file is not None or extra:
            add_design_log(db, d, f"컨펌본{extra}", kind="confirm", file=file)
    else:
        d.status = _design_action(d, "confirm")
        d.confirmed_at = clock.now()
        d.confirmed_by_name = name
        _release_holds(db, d)
        audit.record(db, "confirm", "design", d.id, summary=f"{d.code} {name}")
        add_design_log(db, d, f"고객 컨펌 ({name}){extra}", kind="confirm", file=file)
    if file is not None:
        d.confirmed_file_id = file.id
    elif d.confirmed_file_id is None:  # 마지막으로 올린 파일을 컨펌본으로
        d.confirmed_file_id = last_design_file_id(db, d)


def last_design_file_id(db: Session, d: Design) -> int | None:
    """컨펌본 기본값 (12/28): 이 디자인 게시판에 마지막으로 올린 파일, 없으면 파일 카드의
    지금 디자인 파일, 없으면 예전 진행 현황 로그의 마지막 파일."""
    from app.domain.board.models import BoardFile, BoardPost
    from app.domain.sales import design_files as dfiles

    fid = db.scalar(
        select(BoardFile.file_id)
        .join(BoardPost, BoardPost.id == BoardFile.post_id)
        .where(BoardPost.entity == "design", BoardPost.entity_id == d.id)
        .order_by(BoardFile.id.desc())
        .limit(1)
    )
    if fid:
        return fid
    cur = [f for f in dfiles.of_design(db, d) if f.kind == "design"]
    if cur:
        return cur[0].file_id
    return next((lg.file_id for lg in d.logs if lg.file_id), None)


def _pick(values: dict[str, Any], key: str, default: Any) -> Any:
    v = values.get(key)
    return default if v is None else v


DESIGN_EDITABLE = (
    "source",
    "due_date",
    "print_method",
    "front_colors",
    "front_spot",
    "back_colors",
    "back_spot",
    "spot_numbers",
    "finishing",
    "change_summary",
    "designer_id",
    "design_fee",
    "fee_billing",
    "note",
)


def update_design(db: Session, d: Design, values: dict[str, Any]) -> Design:
    if d.status in ("fixed", "stopped"):
        raise BusinessError("확정·중지된 디자인은 고칠 수 없어요.", "새 버전을 만들어 주세요.")
    if d.status == "confirmed" and any(
        k in values and values[k] != getattr(d, k)
        for k in ("print_method", "front_colors", "front_spot", "back_colors", "back_spot")
    ):
        raise BusinessError(
            "컨펌 뒤에는 인쇄 사양을 바꿀 수 없어요.", "새 버전을 만들어 다시 컨펌을 받아 주세요."
        )
    for k in DESIGN_EDITABLE:
        if k in values:
            setattr(d, k, values[k])
    audit.record(db, "update", "design", d.id, summary=d.code)
    return d


def _design_action(d: Design, action: str) -> str:
    allowed, nxt = rules.DESIGN_ACTIONS[action]
    if d.status not in allowed:
        raise BusinessError(
            f"'{rules.DESIGN_STATUS[d.status]}' 상태에서는 할 수 없는 동작이에요.",
        )
    return nxt


def fix_design(
    db: Session,
    d: Design,
    fee: Decimal | None = None,
    *,
    finish: dict[str, str | None] | None = None,
) -> None:
    """디자인 확정 (12/15): 디자인비(금액)를 남기고, 디자인 버전의 인쇄 사양으로 품목의 인쇄 사양을
    확정한다 (요청값과 다르면 품목 사양이 바뀌고 차수 +1). 청구 방식은 영업이 정한다 → 알림.
    finish: 확정 화면에서 고친 판의 코팅·후가공 (12/25, 디자인 확정 = 인쇄 사양 확정)."""
    if fee is not None:
        if fee < 0:
            raise BusinessError("디자인비는 0 이상이어야 해요.")
        d.design_fee = fee
    transition_design(db, d, "fix")
    item = d.item
    if item.category in md_rules.SPEC_CATEGORIES:
        values: dict[str, Any] = {f: getattr(d, f) for f in md_rules.PRINT_FIELDS}
        values |= {k: v for k, v in (finish or {}).items() if k in ("coating", "finishes")}
        same = all(values[f] == getattr(item, f) for f in values)
        if not (same and item.print_confirmed_at):
            before = {f: getattr(item, f) for f in md_rules.PRINT_FIELDS}
            md.confirm_print(db, item, values, reason=f"디자인 {d.code} 확정")
            add_design_log(db, d, "품목 인쇄 사양 확정 (디자인 작업 값으로)", kind="status")
            if not same:
                _tell_quotes_print_changed(db, d, before)
    add_design_log(db, d, f"디자인비 {d.design_fee:,.0f}원 기록 (청구는 영업)", kind="status")
    _design_changed(db, d)
    # 영업이 견적·발주서 줄에 정한 디자인비와 다를 때만 알린다 (12/24 준비비 한 번)
    differ = [ln for ln in _design_fee_lines(db, d) if prep.fee(ln, "design") != d.design_fee]
    users = _design_sales_users(db, d)
    if users and differ:
        ln = differ[0]
        where = _fee_line_code(db, ln) or "견적·발주서"
        notify.notify(
            db,
            "design_fee",
            f"디자인 {d.code} 확정: 디자인비 {d.design_fee:,.0f}원",
            body=f"{where}의 디자인비는 {prep.fee(ln, 'design'):,.0f}원이에요. "
            "필요하면 고쳐 주세요.",
            link=f"/sales/designs/{d.id}#fee",
            entity="design",
            entity_id=d.id,
            user_ids=users,
        )


def _design_fee_lines(db: Session, d: Design) -> list[QuoteLine | SalesOrderLine]:
    """그 디자인의 디자인비를 영업이 정한 줄: 의뢰한 견적의 그
    품목 줄, 아직 출하 전인 발주서 줄."""
    out: list[QuoteLine | SalesOrderLine] = []
    if d.request_item_id:
        ri = db.get(DesignRequestItem, d.request_item_id)
        req = db.get(DesignRequest, ri.request_id) if ri else None
        if req and req.quote_id:
            out += db.scalars(
                select(QuoteLine).where(
                    QuoteLine.quote_id == req.quote_id, QuoteLine.item_id == d.item_id
                )
            )
    out += db.scalars(
        select(SalesOrderLine).where(
            SalesOrderLine.item_id == d.item_id,
            SalesOrderLine.demand_kind == "order",
            SalesOrderLine.status.not_in(("shipped", "cancelled")),
            SalesOrderLine.design_id.is_(None) | (SalesOrderLine.design_id == d.id),
        )
    )
    return out


def _fee_line_code(db: Session, ln: QuoteLine | SalesOrderLine) -> str | None:
    if isinstance(ln, QuoteLine):
        q = db.get(Quote, ln.quote_id)
        return f"견적 {q.code}" if q else None
    o = db.get(SalesOrder, ln.order_id)
    return f"발주서 {o.code}" if o else None


def set_design_fee(db: Session, d: Design, fee: Decimal) -> None:
    """디자인비 금액 (디자인, 12/16): 작업 중에도 남긴다. 확정 때 이 값이 기본값."""
    if d.status in ("fixed", "stopped"):
        raise BusinessError("확정·중지된 디자인은 디자인비를 고칠 수 없어요.")
    if fee < 0:
        raise BusinessError("디자인비는 0 이상이어야 해요.")
    if fee == d.design_fee:
        return
    before = d.design_fee
    d.design_fee = fee
    audit.record(db, "fee", "design", d.id, summary=f"{d.code} 디자인비 {before:,.0f} → {fee:,.0f}")
    add_design_log(db, d, f"디자인비 {fee:,.0f}원 저장", kind="status")


def _design_sales_users(db: Session, d: Design) -> list[int]:
    """디자인비 청구를 정할 영업: 의뢰·견적을 만든 사람."""
    users: list[int | None] = []
    if d.request_item_id:
        ri = db.get(DesignRequestItem, d.request_item_id)
        req = db.get(DesignRequest, ri.request_id) if ri else None
        users.append(req.created_by if req else None)
        if req and req.quote_id:
            q = db.get(Quote, req.quote_id)
            users.append(q.created_by if q else None)
    return [u for u in dict.fromkeys(users) if u]


# 디자인 작업 진행(시작·시안·회신·확정·중지) → 디자인 의뢰 단계 (request.py가 등록, 12/24)
DESIGN_CHANGED_HOOKS: list[Callable[[Session, Design], None]] = []


def _design_changed(db: Session, d: Design) -> None:
    db.flush()
    for hook in DESIGN_CHANGED_HOOKS:
        hook(db, d)


def transition_design(db: Session, d: Design, action: str) -> None:
    """작업 시작·확정·중지 (시안 발송·회신은 send_proof / reply_proof)."""
    if action not in ("start", "fix", "stop"):
        raise NotFoundError("없는 동작이에요.")
    d.status = _design_action(d, action)
    if action == "fix":
        d.fixed_at = clock.now()
    audit.record(db, action, "design", d.id, summary=d.code)
    label = {"start": "작업 시작", "fix": "디자인 확정", "stop": "중지"}[action]
    add_design_log(db, d, label, kind="status")
    if action != "fix":  # 확정은 인쇄 사양까지 맞춘 뒤 (fix_design)
        _design_changed(db, d)


def send_proof(
    db: Session, d: Design, file: FileObject | None = None, sent_on: date | None = None
) -> DesignProof:
    d.status = _design_action(d, "send")
    p = DesignProof(
        design_id=d.id,
        round=len(d.proofs) + 1,
        sent_on=sent_on or clock.today(),
        file_id=file.id if file else None,
        spec_rev=d.item.spec_rev,  # 시안 기준 사양 차수 (v1.4 3.2)
    )
    d.proofs.append(p)
    db.flush()
    audit.record(db, "send_proof", "design", d.id, summary=f"{d.code} {p.round}차 시안")
    add_design_log(db, d, f"{p.round}차 시안 고객 발송", kind="status", file=file)
    _design_changed(db, d)
    return p


def reply_proof(
    db: Session,
    d: Design,
    result: str,
    *,
    replied_by: str | None = None,
    changes: str | None = None,
    replied_on: date | None = None,
) -> None:
    """고객 회신: 수정 요청 또는 컨펌. 컨펌이면 일시·컨펌자·시안 파일을 고정한다."""
    if result not in ("revision", "confirmed"):
        raise BusinessError("회신 결과는 수정 요청 또는 컨펌이에요.")
    if not d.proofs or d.proofs[-1].result is not None:
        raise BusinessError("회신을 기다리는 시안이 없어요.")
    if result == "revision" and not changes:
        raise BusinessError("수정 요청 내용을 넣어 주세요.")
    if result == "confirmed" and not replied_by:
        raise BusinessError("컨펌한 고객 담당자를 넣어 주세요.", "인쇄 사고 때 근거로 써요.")
    p = d.proofs[-1]
    d.status = _design_action(d, "revise" if result == "revision" else "confirm")
    p.result, p.changes, p.replied_by = result, changes, replied_by
    p.replied_on = replied_on or clock.today()
    if result == "confirmed":
        d.confirmed_at = clock.now()
        d.confirmed_by_name = replied_by
        d.confirmed_file_id = p.file_id
        _release_holds(db, d)
    audit.record(
        db,
        "confirm" if result == "confirmed" else "revision",
        "design",
        d.id,
        summary=f"{d.code} {p.round}차 {replied_by or ''} {changes or ''}".strip(),
    )
    if result == "revision":
        add_design_log(db, d, f"{p.round}차 시안 고객 수정 요청: {changes}", kind="status")
    else:
        add_design_log(db, d, f"{p.round}차 시안 고객 컨펌 ({replied_by})", kind="confirm")
    _design_changed(db, d)


DESIGN_VERSION_KINDS = {"internal": "내부 수정 (뒷자리 +1)", "vendor": "업체 새 데이터 (앞자리 +1)"}


def next_design_ver(db: Session, d: Design, kind: str) -> tuple[int, int]:
    """다음 버전 (앞, 뒤). 업체 새 데이터 = 품목의 가장 큰 앞자리 + 1, 뒤 00.
    내부 수정 = 같은 앞자리에서 가장 큰 뒷자리 + 1 (변경 검토 2.7)."""
    if kind not in DESIGN_VERSION_KINDS:
        raise BusinessError("버전 구분은 내부 수정·업체 새 데이터 중 하나예요.")
    if kind == "vendor":
        top = db.scalar(select(func.max(Design.vendor_ver)).where(Design.item_id == d.item_id))
        return (top or 0) + 1, 0
    top = db.scalar(
        select(func.max(Design.edit_ver)).where(
            Design.item_id == d.item_id, Design.vendor_ver == d.vendor_ver
        )
    )
    return d.vendor_ver, (top or 0) + 1


def new_design_version(
    db: Session, d: Design, change_summary: str | None, kind: str = "internal"
) -> Design:
    """인쇄 내용 변경 → 디자인 버전 올림 (품목 리비전 유지). 앞·뒤 어느 자리가 바뀌어도
    인쇄에 쓰려면 다시 컨펌. 교정지 번호·별색 데이터는 새 버전에서 출력실이 다시 넣는다.
    확정 발주서 라인: 출력 전이면 새 버전으로 바꾸고 재컨펌
    대기, 출력 뒤면 보류 (v1.4 3.6 7.8)."""
    vendor_ver, edit_ver = next_design_ver(db, d, kind)
    new = create_design(
        db,
        {
            "item_id": d.item_id,
            **{k: getattr(d, k) for k in DESIGN_EDITABLE if k != "change_summary"},
            "change_summary": change_summary,
        },
        vendor_ver=vendor_ver,
        edit_ver=edit_ver,
    )
    held = hold_lines_for_design_change(db, d.item_id, new)
    if held:
        audit.record(
            db, "hold", "design", new.id, summary=f"{new.code}: 발주서 라인 {len(held)}건 보류"
        )
    return new


# ---------------------------------------------------------------- 출력실 (변경 검토 2.4)

OUTPUT_FIELDS = ("proof_no", "spot_data")


def update_output_data(db: Session, d: Design, values: dict[str, Any]) -> Design:
    """교정지 번호·별색 데이터 (디자인 버전마다, 디자인부 출력실)."""
    before = {k: getattr(d, k) for k in OUTPUT_FIELDS}
    for k in OUTPUT_FIELDS:
        if k in values:
            v = values[k]
            setattr(d, k, (v.strip() or None) if isinstance(v, str) else v)
    audit.record(
        db,
        "output_data",
        "design",
        d.id,
        before=before,
        after={k: getattr(d, k) for k in OUTPUT_FIELDS},
        summary=f"{d.code} 출력실 데이터",
    )
    return d


def design_layouts(db: Session, d: Design) -> list[Layout]:
    """이 디자인의 품목이 들어간 판 구성 (CIP는 판 구성 × 디자인 버전마다)."""
    return list(
        db.scalars(
            select(Layout)
            .join(LayoutLine, LayoutLine.layout_id == Layout.id)
            .where(LayoutLine.item_id == d.item_id, Layout.status != "stopped")
            .order_by(Layout.code)
        ).unique()
    )


def cip_of(db: Session, layout_id: int, design_id: int) -> CipData | None:
    return db.scalar(
        select(CipData).where(CipData.layout_id == layout_id, CipData.design_id == design_id)
    )


def save_cip(
    db: Session,
    d: Design,
    layout_id: int,
    data: str | None,
    *,
    file_id: int | None = None,
    note: str | None = None,
) -> CipData:
    """CIP 데이터 저장 (판배열 = 판 구성 × 디자인 버전, 디자인부 출력실)."""
    if layout_id not in {lay.id for lay in design_layouts(db, d)}:
        raise BusinessError("이 디자인의 품목이 들어간 판 구성이 아니에요.")
    row = cip_of(db, layout_id, d.id)
    if row is None:
        row = CipData(layout_id=layout_id, design_id=d.id)
        db.add(row)
    row.data = (data or "").strip() or None
    if file_id is not None:
        row.file_id = file_id
    row.note = (note or "").strip() or None
    db.flush()
    audit.record(db, "cip", "design", d.id, summary=f"{d.code} × 판 구성 #{layout_id} CIP")
    return row


@dataclass
class OutputData:
    """품목마스터에 보여줄 출력실 현재 값 (변경 검토 2.4·6장 Q5).
    교정지·별색 = 최신 컨펌 디자인 버전, CIP = 기준 판 구성 × 그 버전."""

    design: Design | None
    cip: CipData | None
    other_layouts: int  # 기준 판 구성 외에 CIP가 있는 판 수


def item_output_data(db: Session, item: Item) -> OutputData:
    did = latest_design_id(db, item.id)
    d = db.get(Design, did) if did else None
    if d is None:
        return OutputData(None, None, 0)
    rows = db.scalars(select(CipData).where(CipData.design_id == d.id)).all()
    base = next((r for r in rows if r.layout_id == item.base_layout_id), None)
    return OutputData(d, base, len([r for r in rows if r is not base]))


def hold_lines_for_design_change(db: Session, item_id: int, new: Design) -> list[SalesOrderLine]:
    """확정 발주서 라인에 디자인 변경 반영. 보류한 라인을 돌려준다.
    출력을 시작하지 않은 Job의 라인은 보류하지 않고 새 버전으로 바꾼다 (재컨펌 전까지 가편성).
    출력을 시작했으면 지금처럼 보류 → Job 보류·편성 해제·판 폐기 (재컨펌되면 풀림)."""
    lines = db.scalars(
        select(SalesOrderLine)
        .join(SalesOrder)
        .where(
            SalesOrderLine.item_id == item_id,
            SalesOrder.status == "confirmed",
            SalesOrderLine.status.notin_(("produced", "shipped", "cancelled")),
        )
    ).all()
    started: set[int] = set()
    for check in PLATE_STARTED_CHECKS:
        started |= check(db, list(lines))
    swap = [ln for ln in lines if ln.id not in started]
    held = [ln for ln in lines if ln.id in started]
    why = f"디자인 변경 {new.code}"
    for ln in swap:
        ln.design = new  # 관계로 바꿔야 같은 세션의 ln.design도 새 버전
    reset_due(db, [ln for ln in swap if ln.released_at is None], why)
    if swap:
        db.flush()
        for hook in DESIGN_SWAP_HOOKS:  # 생산: Job 디자인 버전 교체, 재컨펌 전까지 가편성
            hook(db, swap, why)
    for ln in held:
        ln.on_hold = True
        ln.hold_reason = f"{why} 재컨펌 대기"
    for hook in LINE_HOLD_HOOKS:  # M4: Job 보류·인쇄 편성 해제 (11.5)
        hook(db, held, True)
    return held


def _release_holds(db: Session, d: Design) -> None:
    """재컨펌되면 보류 라인의 디자인 버전을 교체하고 보류를 푼다 (7.8).
    등록 상태 발주서에서 디자인이 없던 라인에도 이 버전을 붙인다."""
    released = list(
        db.scalars(
            select(SalesOrderLine).where(
                SalesOrderLine.item_id == d.item_id, SalesOrderLine.on_hold.is_(True)
            )
        )
    )
    for ln in released:
        ln.design_id = d.id
        ln.on_hold = False
        ln.hold_reason = None
    for hook in LINE_HOLD_HOOKS:
        hook(db, released, False)
    attached = list(
        db.scalars(
            select(SalesOrderLine)
            .join(SalesOrder)
            .where(
                SalesOrderLine.item_id == d.item_id,
                SalesOrderLine.design_id.is_(None),
                SalesOrderLine.status != "cancelled",
                SalesOrder.status.in_(("draft", "confirmed")),
            )
        )
    )
    for ln in attached:
        ln.design = d
    db.flush()
    if done := [ln for ln in attached if ln.released_at is not None]:
        for hook in DESIGN_ATTACH_HOOKS:  # 디자인 전에 확인한 생산 오더 (12/31, 4-2)
            hook(db, done)
    for hook in DESIGN_READY_HOOKS:  # 생산: 디자인을 기다리던 출력·인쇄에 알림 (12/31, 4-3)
        hook(db, d.id)
    notify_due_ready(db, item_id=d.item_id)  # 디자인·목형이 다 되면 담당 영업에 알림 (3.1)


def confirm_deadline(d: Design, lead_days: int) -> date | None:
    """컨펌 기한 = 희망 납기 − 생산 리드타임 (10.2 컨펌 대기 경고)."""
    return d.due_date - timedelta(days=lead_days) if d.due_date else None


def design_alert(db: Session, d: Design, today: date | None = None) -> str | None:
    """'late'(기한 지남) / 'soon'(기한 임박) / None."""
    if d.status not in rules.DESIGN_OPEN:
        return None
    deadline = confirm_deadline(d, setting.get(db, setting.DESIGN_CONFIRM_LEAD_DAYS))
    if deadline is None:
        return None
    today = today or clock.today()
    if deadline < today:
        return "late"
    if deadline <= today + timedelta(days=setting.get(db, setting.DESIGN_WARN_BEFORE_DAYS)):
        return "soon"
    return None


# ================================================================ 발주서 (7·13.3)


def create_order(db: Session, values: dict[str, Any]) -> SalesOrder:
    cust = _customer(db, values.get("customer_id"))
    today = values.get("order_date") or clock.today()
    o = SalesOrder(
        code=numbering.next_number(db, "sales_order", date=today),
        customer_id=cust.id,
        quote_id=values.get("quote_id"),
        order_date=today,
        due_date=values.get("due_date"),
        customer_po=values.get("customer_po"),
        note=values.get("note"),
        status="draft",
    )
    db.add(o)
    db.flush()
    audit.record(db, "create", "sales_order", o.id, summary=o.code)
    return o


def update_order(db: Session, o: SalesOrder, values: dict[str, Any]) -> SalesOrder:
    if o.status == "cancelled":
        raise BusinessError("취소된 발주서는 고칠 수 없어요.")
    for k in ("due_date", "note"):
        if k in values:
            setattr(o, k, values[k])
    audit.record(db, "update", "sales_order", o.id, summary=o.code)
    return o


def _order_open(o: SalesOrder) -> None:
    if o.status != "draft":
        raise BusinessError("등록 상태 발주서에서만 품목을 넣고 뺄 수 있어요.")


def _active(o: SalesOrder) -> list[SalesOrderLine]:
    return [ln for ln in o.lines if ln.status != "cancelled"]


def add_order_line(db: Session, o: SalesOrder, values: dict[str, Any]) -> SalesOrderLine:
    """발주서 라인. 박스만 넣으면 구성품 속지가 자동으로 붙는다 (13.3 ⑤)."""
    _order_open(o)
    item = _product(db, values.get("item_id"), o.customer_id)
    if item.category == "I" and not item.sellable:
        raise BusinessError(
            f"{item.code}은(는) 단품 판매 품목이 아니에요.",
            "박스를 넣으면 구성품으로 자동으로 붙어요.",
        )
    qty = Decimal(values.get("qty") or 0)
    if qty <= 0:
        raise BusinessError("수량은 0보다 커야 해요.")
    layout_id = values.get("layout_id") or item.base_layout_id
    design_id = values.get("design_id") or latest_design_id(db, item.id)
    line = SalesOrderLine(
        seq=max((ln.seq for ln in o.lines), default=0) + 10,
        item_id=item.id,
        demand_kind="order",
        qty=qty,
        unit_price=values.get("unit_price") or Decimal(0),
        due_date=values.get("due_date") or o.due_date,
        layout_id=layout_id,
        design_id=design_id,
        ctp=values.get("ctp") is not False,  # 처음 값은 CTP (12/31)
        quote_tier_id=values.get("quote_tier_id"),
        option_box_id=values.get("option_box_id"),
        note=values.get("note"),
        split_delivery=bool(values.get("split_delivery")),
        spec_rev=item.spec_rev,
        status="registered",
    )
    line.amount = (line.unit_price * qty).quantize(Decimal(1))
    # 준비비 (12/24): 견적에서 넘어온 값, 없으면 새로 만들 디자인·목형·판만 기준 단가
    fees = values.get("prep")
    if fees is None:
        lay = db.get(Layout, layout_id) if layout_id else None
        first = layout_id is None or all(
            x.layout_id != layout_id for x in _active(o) if x.demand_kind == "order"
        )
        bought = item.category == "F" and item.procurement == "buy"
        fees = {} if bought else prep.defaults(db, item, lay, first=first)
    prep.set_fees(
        line,
        dict(fees),
        values.get("prep_billing") or setting.get(db, setting.PREP_COST_BILLING),
    )
    o.lines.append(line)
    db.flush()
    if not bought_product(line):  # 사서 파는 완제품은 구성품을 따로 잡지 않는다
        _add_bom_children(db, o, line)
    order_notes.ensure(db, o)  # 판·제품 비고를 발주서로 복사 (12/26)
    audit.record(db, "add_line", "sales_order", o.id, summary=f"{o.code} {item.code} {qty:g}")
    return line


def _add_bom_children(db: Session, o: SalesOrder, parent: SalesOrderLine) -> None:
    """구성품(속지·인서트)을 종속 라인으로. 부속품(패드 등)은 자재라 MRP에서 (v1.4 3.3)."""
    lay = db.get(Layout, parent.layout_id) if parent.layout_id else None
    for b in _components(db, parent.item_id):
        child = b.child
        if child.category != "I":
            continue
        same = layout_line_of(lay, child.id) is not None
        # 판 구성에 같이 앉았으면 같은 판, 아니면 구성품 조달 방법 (판 구성은 나중에 고를 수 있다)
        supply = "same_sheet" if same else b.supply
        o.lines.append(
            SalesOrderLine(
                seq=parent.seq,
                item_id=child.id,
                demand_kind="bom",
                parent_line_id=parent.id,
                qty=parent.qty * b.qty,
                unit_price=Decimal(0),
                amount=Decimal(0),
                due_date=parent.due_date,
                layout_id=parent.layout_id if same else child.base_layout_id,
                ctp=parent.ctp,
                design_id=latest_design_id(db, child.id),
                supply=supply,
                split_delivery=parent.split_delivery,
                status="registered",
            )
        )
    db.flush()


def _children(o: SalesOrder, line: SalesOrderLine) -> list[SalesOrderLine]:
    return [ln for ln in o.lines if ln.parent_line_id == line.id]


ORDER_LINE_EDITABLE = (
    "qty",
    "unit_price",
    "due_date",
    "layout_id",
    "design_id",
    "supply",
    "note",
    "split_delivery",
)


def set_order_prep(
    db: Session,
    o: SalesOrder,
    line: SalesOrderLine,
    values: dict[str, Any] | None,
    billing: str | None,
    rows: list[tuple[str, Decimal]] | None = None,
) -> None:
    """발주서 줄 준비비 (영업, 12/24). 생산 확정 뒤에도
    고친다. 이미 명세서에 넣은 칸은 못 고친다."""
    if o.status == "cancelled" or line.status == "cancelled":
        raise BusinessError("취소된 발주서·라인은 고칠 수 없어요.")
    if line.demand_kind != "order":
        raise BusinessError("구성품 줄은 준비비를 따로 두지 않아요. 상위 제품 줄에 넣어 주세요.")
    _check_prep_kinds(db, [k for k, _ in rows or []] + list(values or {}))
    done = {k for _, k in prep.billed(db, [line.id])}
    before = prep.fees(line), line.prep_billing
    after = dict(rows) if rows is not None else {**before[0], **(values or {})}
    names = prep.line_labels(prep.labels(db), line)
    for k in done:
        v = after.get(k, Decimal(0))
        if (v is not None and v != before[0].get(k, Decimal(0))) or (
            billing and billing != line.prep_billing
        ):
            raise BusinessError(
                f"{names.get(k, k)}는 이미 거래명세서에 넣었어요.",
                "출하의 거래명세서에서 그 줄을 뺀 뒤 고쳐 주세요.",
            )
    if rows is not None:
        prep.replace_fees(line, rows, billing)
    else:
        prep.set_fees(line, values or {}, billing)
    db.flush()
    if (prep.fees(line), line.prep_billing) != before:
        audit.record(
            db,
            "prep",
            "sales_order",
            o.id,
            summary=f"{o.code} {line.item.code} 준비비 {_prep_text(db, line)}",
        )


def released(o: SalesOrder, line: SalesOrderLine) -> bool:
    """생산 확정한 라인 (12/18 잠금): 수량 변경·취소는 생산관리 승인을 거친다."""
    return o.status == "confirmed" and line.released_at is not None


def update_order_line(
    db: Session,
    o: SalesOrder,
    line: SalesOrderLine,
    values: dict[str, Any],
    *,
    approved: bool = False,
) -> list[str]:
    """라인 수정. 1차 확정 뒤에도 생산 확정 전이면 판 구성·디자인·납기를 고친다 (3.1).
    납기 확정 뒤 이 칸이 바뀌면 납기 확정을 되돌린다. 생산 확정 뒤에는 수량·납기만, 생산관리
    승인을 받아서 (12/18, approved = 승인한 변경 요청을 반영할 때). 7.8: Job 투입 시트 재계산."""
    if o.status == "cancelled" or line.status == "cancelled":
        raise BusinessError("취소된 발주서·라인은 고칠 수 없어요.")
    qty = values.get("qty")
    if line.option_box_id and not approved:
        _check_quote_line(line, values)
    if released(o, line) and qty is not None and qty != line.qty and not approved:
        raise BusinessError(
            "생산 확정한 라인이라 수량 변경은 생산관리 승인을 거쳐요.",
            "라인의 [고치기]에서 수량을 넣으면 변경 요청이 생산관리로 가요.",
        )
    warnings: list[str] = []
    changed = {
        k for k in values if values[k] is not None and k != "qty" and values[k] != getattr(line, k)
    }
    if released(o, line) and changed:
        if changed - {"due_date"}:
            raise BusinessError(
                "생산 확정한 라인은 수량·납기만 바꿀 수 있어요.",
                "다른 변경은 라인을 취소하고 다시 넣어 주세요.",
            )
        if not approved:
            raise BusinessError(
                "생산 확정한 라인이라 납기 변경은 생산관리 승인을 거쳐요.",
                "라인의 [고치기]에서 납기를 넣으면 변경 요청이 생산관리로 가요.",
            )
    if values.get("design_id"):
        d = _get(db, Design, values["design_id"], "디자인")
        if d.item_id != line.item_id:
            raise BusinessError("다른 품목의 디자인이에요.")
    if "supply" in values and values["supply"] and line.demand_kind != "bom":
        values = {k: v for k, v in values.items() if k != "supply"}
    old_qty = line.qty
    for k in ORDER_LINE_EDITABLE:
        if k in values and values[k] is not None:
            setattr(line, k, values[k])
    if line.qty <= 0:
        raise BusinessError("수량은 0보다 커야 해요.")
    line.amount = (line.unit_price * line.qty).quantize(Decimal(1))
    if "due_date" in changed and o.status == "confirmed" and bought_product(line):
        _keep_first_due(o, line)  # 납기 없이 1차 확정한 구매품: 처음 넣은 납기
    if changed & {"layout_id", "design_id", "due_date"} and o.status == "confirmed":
        db.flush()
        db.refresh(line)  # 바뀐 layout·design 관계를 다시 읽는다
        if reset_due(db, [line], "라인 변경"):
            warnings.append(f"{line.item.code} 납기 확정을 되돌렸어요. 다시 확정해 주세요.")
    if "split_delivery" in changed:  # 분할 납품은 구성품 라인도 같이 (생산 확정 전까지만)
        for ch in _children(o, line):
            ch.split_delivery = line.split_delivery
    if "due_date" in changed and released(o, line):  # 승인한 납기 변경: 구성품 라인도 같이
        for ch in _children(o, line):
            ch.due_date = line.due_date
    if line.qty != old_qty:
        for ch in _children(o, line):
            bom_qty = ch.qty / old_qty if old_qty else Decimal(0)
            ch.qty = line.qty * bom_qty
        if o.status == "confirmed" and line.released_at is not None:
            warnings.append(
                f"{line.item.code} 수량 {old_qty:g} → {line.qty:g}: Job 투입 시트를 다시 계산해요. "
                "이미 발주했거나 작업에 들어갔다면 구매·생산 담당자에게 알려 주세요."
            )
    if "layout_id" in changed:  # 새 판의 비고 (12/26)
        db.flush()
        order_notes.ensure(db, o)
    db.flush()
    audit.record(
        db,
        "update_line",
        "sales_order",
        o.id,
        summary=f"{o.code} {line.item.code} 수량 {old_qty:g} → {line.qty:g}",
    )
    return warnings


def set_ctp(db: Session, o: SalesOrder, line: SalesOrderLine, ctp: bool) -> None:
    """CTP 표시 변경 (12/31): 판 하나에 하나라 같은 판 구성 라인을 같이 바꾼다. 표시만 하고 판재·
    판비·재고는 그대로. 확정 뒤에는 출력 시작 전까지만 (출력실이 보고 필름 출력을 판단한다)."""
    if o.status == "cancelled" or line.status == "cancelled":
        raise BusinessError("취소된 발주서·라인은 고칠 수 없어요.")
    if line.ctp == ctp:
        return
    if line.layout_id is not None:
        lines = [ln for ln in _active(o) if ln.layout_id == line.layout_id]
    else:
        lines = [line, *_children(o, line)]
    if o.status == "confirmed":
        for hook in CTP_HOOKS:
            hook(db, lines, ctp)
    for ln in lines:
        ln.ctp = ctp
    db.flush()
    names = ", ".join(ln.item.code for ln in lines)
    audit.record(
        db,
        "ctp",
        "sales_order",
        o.id,
        summary=f"{o.code} {names} {'CTP' if ctp else 'CTP 아님'}",
    )


def _check_quote_line(line: SalesOrderLine, values: dict[str, Any]) -> None:
    """견적에서 온 줄 (12/31, 3a): 수량·단가는 확정 견적 그대로. 생산 확정 뒤 수량 변경은
    생산관리 승인(approved)으로만."""
    for k, label in (("qty", "수량"), ("unit_price", "단가")):
        v = values.get(k)
        if v is not None and v != getattr(line, k):
            raise BusinessError(
                f"견적에서 온 줄이라 {label}는 견적에서 정해요.",
                "바꾸려면 발주서를 취소하고 견적을 다시 확정해 전환해 주세요.",
            )


def delete_order_line(db: Session, o: SalesOrder, line: SalesOrderLine) -> None:
    _order_open(o)
    if line.option_box_id:
        raise BusinessError(
            "견적에서 온 줄은 뺄 수 없어요.", "필요하면 줄을 취소하거나 발주서를 취소해 주세요."
        )
    if line.demand_kind == "bom":
        raise BusinessError("구성품 라인은 상위 라인을 빼면 같이 빠져요.")
    for ch in _children(o, line):
        o.lines.remove(ch)
    o.lines.remove(line)
    db.flush()


def cancel_order_line(
    db: Session, o: SalesOrder, line: SalesOrderLine, *, approved: bool = False
) -> list[str]:
    """부분 취소 (7.8). 확정 뒤면 재계산 경고. 생산 확정한 라인은 생산관리 승인 뒤 (12/18)."""
    if line.demand_kind == "bom":
        raise BusinessError("구성품 라인은 상위 라인을 취소하면 같이 취소돼요.")
    if line.status == "cancelled":
        return []
    if released(o, line) and not approved:
        raise BusinessError(
            "생산 확정한 라인이라 취소는 생산관리 승인을 거쳐요.",
            "[부분 취소]를 누르면 취소 요청이 생산관리로 가요.",
        )
    lines = [line, *_children(o, line)]
    for ln in lines:
        ln.status = "cancelled"
    audit.record(db, "cancel_line", "sales_order", o.id, summary=f"{o.code} {line.item.code}")
    if o.status != "confirmed":
        return []
    out: list[str] = []
    for hook in LINE_CANCEL_HOOKS:
        out += hook(db, lines, f"{o.code} 라인 취소")
    return out


def newer_revisions(db: Session, line: SalesOrderLine) -> list[Item]:
    """이 라인 품목의 뒤 리비전 (사용 중): 「리비전으로 바꾸기」에서 고른다 (12/25 Q3)."""
    it = line.item
    if it.serial is None or line.demand_kind != "order":
        return []
    return list(
        db.scalars(
            select(Item)
            .where(
                Item.category == it.category,
                Item.customer_id == it.customer_id,
                Item.serial == it.serial,
                Item.revision > (it.revision or 0),
                Item.is_active.is_(True),
            )
            .order_by(Item.revision.desc())
        )
    )


REVISION_HOLD = "리비전 {code}로 바꾸기 (출력 시작) — 계속할지 바꿀지 정해 주세요"


def revision_hold_item(db: Session, line: SalesOrderLine) -> Item | None:
    """리비전 바꾸기로 보류한 라인의 새 리비전 (보류 사유에 코드가 있다)."""
    if not line.on_hold or not (line.hold_reason or "").startswith("리비전 "):
        return None
    code = (line.hold_reason or "").split(" ", 2)[1].removesuffix("로")
    return db.scalar(select(Item).where(Item.code == code))


def resolve_revision_hold(
    db: Session, o: SalesOrder, line: SalesOrderLine, action: str
) -> list[str]:
    """출력을 시작해 보류한 라인 (생산리더): continue = 앞 리비전으로 계속, swap = 새 리비전으로."""
    new = revision_hold_item(db, line)
    if new is None:
        raise BusinessError("리비전 바꾸기로 보류한 라인이 아니에요.")
    line.on_hold = False
    line.hold_reason = None
    if action == "continue":
        for hook in LINE_HOLD_HOOKS:
            hook(db, [line], False)
        audit.record(db, "unhold", "sales_order", o.id, summary=f"{o.code} {line.item.code} 계속")
        return [f"{line.item.code} 그대로 계속해요"]
    if action != "swap":
        raise BusinessError("계속할지 바꿀지 골라 주세요.")
    return swap_line_revision(db, o, line, new, force=True)


def swap_line_revision(
    db: Session, o: SalesOrder, line: SalesOrderLine, new: Item, *, force: bool = False
) -> list[str]:
    """리비전으로 바꾸기 (12/25 Q3, 생산리더 승인 뒤): 출력 전이면 이 라인을 취소하고 새 리비전
    라인을 넣는다 (Job 정리는 라인 취소와 같다. 새 라인은 생산 확정을 다시 한다). 출력을
    시작했으면 라인을 보류한다 (디자인 새 버전과 같은 길): 생산리더가 계속할지 취소할지 정한다."""
    if line.status == "cancelled":
        raise BusinessError("취소된 라인이에요.")
    if new.id not in {r.id for r in newer_revisions(db, line)}:
        raise BusinessError(f"{line.item.code}의 뒤 리비전이 아니에요: {new.code}")
    started: set[int] = set()
    for check in () if force else PLATE_STARTED_CHECKS:
        started |= check(db, [line])
    if line.id in started:
        line.on_hold = True
        line.hold_reason = REVISION_HOLD.format(code=new.code)
        for hook in LINE_HOLD_HOOKS:
            hook(db, [line], True)
        audit.record(
            db, "hold", "sales_order", o.id, summary=f"{o.code} {line.item.code} → {new.code} 보류"
        )
        return [
            f"{line.item.code} 출력을 시작해 라인을 보류했어요 "
            "(발주서 화면에서 생산리더가 계속할지 바꿀지 정해요)"
        ]
    out = cancel_order_line(db, o, line, approved=True)
    swapped = SalesOrderLine(
        seq=line.seq,
        item_id=new.id,
        demand_kind="order",
        qty=line.qty,
        unit_price=line.unit_price,
        amount=line.amount,
        due_date=line.due_date,
        layout_id=new.base_layout_id,
        design_id=latest_design_id(db, new.id),
        ctp=line.ctp,
        quote_tier_id=line.quote_tier_id,
        note=line.note,
        split_delivery=line.split_delivery,
        spec_rev=new.spec_rev,
        status="registered",
    )
    swapped.prep_billing = line.prep_billing  # 준비비는 앞 라인 것 그대로
    swapped.prep_fees = [
        PrepFee(kind=f.kind, amount=f.amount, seq=f.seq, name=f.name) for f in line.prep_fees
    ]
    o.lines.append(swapped)
    db.flush()
    _add_bom_children(db, o, swapped)
    order_notes.ensure(db, o)  # 새 리비전의 비고 (12/26)
    audit.record(
        db, "add_line", "sales_order", o.id, summary=f"{o.code} {line.item.code} → {new.code}"
    )
    return [*out, f"{new.code} 라인을 넣었어요 (생산 확정을 다시 해 주세요)"]


# ---------------------------------------------------------------- 판 구성 탭·확정 검증 (7.2·7.3)


@dataclass
class JobItem:
    line: SalesOrderLine
    plan: job_calc.ItemPlan


@dataclass
class JobPlan:
    """발주서 확정 시 생길 Job 하나 (같은 판 구성을 지정한 라인 묶음)."""

    no: int
    layout: Layout
    yield_: Decimal
    input_sheets: int
    spare_sheets: int
    plates: int
    items: list[JobItem]
    ctp: bool = True
    prep: list[tuple[str, str]] = field(default_factory=list)  # (PP 코드, 이유)
    notes: list[str] = field(default_factory=list)  # 안내 (예: 재고 먼저 충당)


@dataclass
class OrderCheck:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    overrun: list[str] = field(default_factory=list)  # "n% 초과" 표시만 (영업부 소관, 3.3)
    jobs: list[JobPlan] = field(default_factory=list)
    buy_lines: list[SalesOrderLine] = field(default_factory=list)  # 구매로 조달하는 속지
    # 별도 생산 속지 중 재고로 충당하는 수량 (14.2 ①). 다 채우면 Job을 만들지 않는다
    stock_cover: dict[int, Decimal] = field(default_factory=dict)
    lines: list[SalesOrderLine] = field(default_factory=list)  # 검사한 라인 (생산 확정 대상)

    @property
    def ok(self) -> bool:
        return not self.errors


def design_ready(ln: SalesOrderLine) -> bool:
    """디자인이 필요한 품목(인쇄·후공정)이면 컨펌된 디자인 버전이 있어야 한다. 아니면 늘 준비됨."""
    plate = plate_of(ln)
    return (
        plate is None
        or not needs_design(plate)
        or (ln.design is not None and ln.design.status in rules.DESIGN_USABLE)
    )


def check_order(
    db: Session, o: SalesOrder, lines: list[SalesOrderLine] | None = None
) -> OrderCheck:
    """생산 확정 검증 (7.3) + 준비 작업 생성 조건. lines를 주지 않으면 생산 확정 전 라인 전부.
    화면의 '확정 검증'·'판 구성' 탭과 생산 확정(스케줄잡)이 이 결과를 쓴다.
    구매해서 파는 완제품은 생산 확정 대상이 아니다 (변경 검토 3.2)."""
    chk = OrderCheck()
    if lines is None:
        lines = [ln for ln in _active(o) if ln.released_at is None]
    lines = [ln for ln in lines if not bought_product(ln)]
    chk.lines = list(lines)
    if not lines:
        chk.errors.append("생산 확정할 품목이 없어요.")
        return chk
    groups: dict[int, list[SalesOrderLine]] = {}
    for ln in lines:
        item = ln.item
        if ln.demand_kind == "bom" and ln.supply == "buy":
            chk.buy_lines.append(ln)
            continue
        if ln.demand_kind == "bom" and ln.supply == "make":
            # 충당 순서 (14.2): 가용 재고 → 남은 수량만 별도 Job
            stock = min(sum((h(db, o, ln) for h in COMPONENT_STOCK_CHECKS), Decimal(0)), ln.qty)
            if stock > 0:
                chk.stock_cover[ln.id] = stock
            if stock >= ln.qty:
                continue
        if item.is_incomplete:  # [확인] 단계 대신 필수 칸을 본다 (12/21)
            chk.errors.append(f"{item.code} 품목에 빈 필수 칸이 있어요: {item.missing_fields}")
        # ⑦ 디자인 컨펌은 생산 확인을 막지 않는다 (12/31, 4-2): 출력·인쇄 공정이 기다린다
        if ln.on_hold:
            chk.errors.append(f"{item.code} 보류 중: {ln.hold_reason}")
        if ln.layout_id is None:
            chk.errors.append(f"{item.code} 판 구성을 골라 주세요.")
            continue
        groups.setdefault(ln.layout_id, []).append(ln)

    spare = setting.get(db, setting.DEFAULT_SPARE_SHEETS)
    for no, (layout_id, glines) in enumerate(groups.items(), start=1):
        lay = db.get(Layout, layout_id)
        assert lay is not None
        # ① 판 구성 확정
        if lay.status != "confirmed":
            chk.errors.append(f"판 구성 {lay.code}이(가) 확정 상태가 아니에요.")
        # ② 판 구성 품목 = 발주서 라인·구성품
        lay_items = {ll.item_id: ll for ll in lay.lines}
        line_items = {ln.item_id for ln in glines}
        for ll in lay.lines:
            if ll.item_id not in line_items:
                chk.errors.append(
                    f"판 구성 {lay.code}의 {ll.item.code}이(가) 발주서에 없어요 "
                    "(구성품 조달 '같은 판' 또는 다른 판 구성)."
                )
        for ln in glines:
            if ln.item_id not in lay_items:
                chk.errors.append(f"{ln.item.code}이(가) 판 구성 {lay.code}에 없어요.")
        # ③·④ 시트 자재·분할 전 공정: 판 사양이라 같은 판이면 같다 (12/24 판 먼저 구조)
        if not lay.sheet_item_id:
            chk.errors.append(f"판 구성 {lay.code}에 원지·원단이 없어요.")
        steps = tuple(ln.process_code for ln in md.plate_routing_lines(db, lay.id))
        if not steps:
            chk.errors.append(f"판 구성 {lay.code}에 공정(분할 전)이 없어요.")
        # 투입 시트·예상 생산 (7.4·7.5)
        valid = [ln for ln in glines if ln.item_id in lay_items]
        if not valid:
            continue
        rc = routing_cost(db, valid[0].item_id, lay.id)
        demands = [
            job_calc.ItemDemand(
                ln.item.code,
                int(ln.qty - chk.stock_cover.get(ln.id, Decimal(0))),
                lay_items[ln.item_id].up,
            )
            for ln in valid
        ]
        plan = job_calc.plan_input(demands, rc.yield_, spare)
        items = [JobItem(ln, p) for ln, p in zip(valid, plan.items, strict=True)]
        plates = plate_count(lay)
        jp = JobPlan(no, lay, rc.yield_, plan.input_sheets, spare, plates, items)
        jp.ctp = all(ln.ctp for ln in valid)  # 표시만: 하나라도 아니면 「CTP 아님」 (12/31)
        # 사내 출력 (12/18): 사용 판재에 단가가 없으면 알림
        steps_plate = plates and md_rules.PLATE_PROCESS in steps
        if steps_plate and (gap := md.plate_price(db, md.press_of(db, lay)).gap):
            chk.warnings.append(f"{lay.code}: {gap}")
        for ln in valid:
            if ln.id in chk.stock_cover:
                jp.notes.append(
                    f"{ln.item.code} 재고 {chk.stock_cover[ln.id]:,.0f}EA 먼저 충당, "
                    f"남은 {ln.qty - chk.stock_cover[ln.id]:,.0f}EA 생산 (14.2)"
                )
        # ⑤ 초과 생산: 경고·사유 없이 표시만 (영업부 소관, 변경 검토 3.3)
        for it in items:
            if it.plan.overrun_qty > 0:
                chk.overrun.append(
                    f"{it.line.item.code} {overrun_label(it.plan.overrun_ratio)} "
                    f"({it.plan.overrun_qty:,}EA)"
                )
        # ⑥ 세트 조 비율 = 구성품 개수 비율
        for ln in valid:
            if ln.demand_kind != "bom" or ln.parent_line_id is None:
                continue
            parent = next((p for p in valid if p.id == ln.parent_line_id), None)
            if parent is None:
                continue
            bom_qty = ln.qty / parent.qty
            msg = layout_calc.check_set_ratio(
                lay_items[parent.item_id].up, lay_items[ln.item_id].up, bom_qty
            )
            if msg:
                chk.warnings.append(f"{lay.code}: {msg}")
        # 준비 작업 (7.3 끝 두 줄, 10.1)
        # 판배열은 목형실이 확정한 판 구성(①)을 그대로 쓴다: 생산 준비 작업 아님 (12/17)
        # 판배열에 칸마다 연결된 목형·판 (12/17, n:1): 빈 칸이 있으면 준비 작업.
        # 수지판 조달 = 외주사 직접(원단 외주 인쇄)이면 수지판 칸이 없다
        gaps = tools.missing(db, lay.id, tools.needed(db, lay))
        if any(k == "MD" for k, _ in gaps):
            jp.prep.append(("PP03", "이 판 구성의 목형이 없어요"))
        foil = [pd.name for k, d in gaps if k == "MT" and d and (pd := db.get(ProcessDetail, d))]
        if foil:
            jp.prep.append(("PP04", f"박·형압판이 없어요 ({', '.join(foil)})"))
        if any(k == "MP" for k, _ in gaps):
            jp.prep.append(("PP05", "플렉소 인쇄이고 수지판이 없어요"))
        chk.jobs.append(jp)
    return chk


# M3가 등록: 별도 생산 속지 라인의 가용 재고 (충당 순서 14.2 ①). (db, 발주서, 라인) → 수량
COMPONENT_STOCK_CHECKS: list[Callable[[Session, SalesOrder, SalesOrderLine], Decimal]] = []
# M4가 등록: 발주서 라인 보류/해제 → Job 보류·인쇄 편성 해제 (7.8, 11.5). (db, lines, held)
LINE_HOLD_HOOKS: list[Callable[[Session, list[SalesOrderLine], bool], None]] = []
# 생산이 등록: 디자인 변경 시 출력을 이미 시작한 Job의 발주서 라인 id (그 라인만 보류, v1.4 3.6)
PLATE_STARTED_CHECKS: list[Callable[[Session, list[SalesOrderLine]], set[int]]] = []
# 생산이 등록: 출력 전 디자인 변경 → Job 디자인 버전 교체, 재컨펌 전까지 가편성. (db, lines, 사유)
DESIGN_SWAP_HOOKS: list[Callable[[Session, list[SalesOrderLine], str], None]] = []
# 생산이 등록: 디자인 없이 생산 확인한 라인에 컨펌된 디자인이 붙으면 Job 품목에도 (12/31)
DESIGN_ATTACH_HOOKS: list[Callable[[Session, list[SalesOrderLine]], None]] = []
# 생산이 등록: 디자인이 컨펌되면 기다리던 Job에 알림 (12/31, 4-3). (db, 디자인 id)
DESIGN_READY_HOOKS: list[Callable[[Session, int], None]] = []
# M3(Job·MRP)가 여기에 등록해 생산 확정 시 Job·준비 작업·발주서를 만든다 (13.3 ⑥, 3.2).
# final = 이번에 발주서의 남은 생산 라인이 모두 확정됨 (선발주 맞춰 보기를 끝낼 때)
ORDER_RELEASED_HOOKS: list[Callable[[Session, SalesOrder, OrderCheck, bool], object]] = []
# 다른 모듈이 목록 표시 플래그를 더한다 (예: Job 예상 완료일 > 납기 → 'risk').
ORDER_FLAG_CHECKS: list[Callable[[Session, SalesOrder], list[str]]] = []
# 생산이 등록: 확정 뒤 CTP 표시 변경 → 출력 시작 여부 검사, Job 표시 변경 (12/31)
CTP_HOOKS: list[Callable[[Session, list[SalesOrderLine], bool], None]] = []
# M3~M5가 등록: 확정 뒤 발주서·라인 취소 → Job 취소·편성 해제·외주 취소. 경고·처리 내용을
# 돌려준다
LINE_CANCEL_HOOKS: list[Callable[[Session, list[SalesOrderLine], str | None], list[str]]] = []


def overrun_label(ratio: Decimal) -> str:
    return f"{ratio * 100:.0f}% 초과"


def bought_product(ln: SalesOrderLine) -> bool:
    """구매해서 파는 완제품 (조달 = 구매): 판 구성·생산 확정 없이 영업이 구매 발주한다."""
    return ln.demand_kind == "order" and ln.item.category == "F" and ln.item.procurement == "buy"


def _top(o: SalesOrder, ln: SalesOrderLine) -> SalesOrderLine:
    """구성품 라인은 상위 라인의 납기 확정을 따른다."""
    if ln.parent_line_id is None:
        return ln
    return next((p for p in o.lines if p.id == ln.parent_line_id), ln)


def _needs_die(ln: SalesOrderLine) -> bool:
    return not bought_product(ln) and not (ln.demand_kind == "bom" and ln.supply == "buy")


def _needs_design(ln: SalesOrderLine) -> bool:
    plate = plate_of(ln)
    return (
        plate is not None
        and needs_design(plate)
        and not (ln.demand_kind == "bom" and ln.supply == "buy")
    )


def design_done(ln: SalesOrderLine) -> bool:
    """디자인 확정 단계 끝: 컨펌된 디자인 버전 + 디자인실 인쇄 사양 확정 (12/18).
    인쇄 사양은 판에 하나 (12/24): 같은 판의 다른 제품으로 판 인쇄 사양을 확정했으면 그것으로."""
    plate = plate_of(ln)
    return design_ready(ln) and plate is not None and plate.print_confirmed_at is not None


def die_done(ln: SalesOrderLine) -> bool:
    """목형 확정 단계 끝: 판 구성 확정 + 목형실 칼사이즈 확정 (12/18, 칼사이즈는 판에 하나)."""
    return (
        ln.layout is not None
        and ln.layout.status == "confirmed"
        and ln.layout.blank_confirmed_at is not None
    )


def line_waiting(ln: SalesOrderLine) -> list[str]:
    """납기 최종 확정·생산 확정을 막는 것: 'design'(디자인 미확정) / 'die'(목형 미확정) (3.1).
    디자인 미확정 = 인쇄 품목인데 컨펌된 디자인이 없거나 인쇄 사양 확정 전.
    목형 미확정 = 판 구성이 없거나 확정 전, 또는 칼사이즈 확정 전 (12/18)."""
    out: list[str] = []
    if _needs_design(ln) and not design_done(ln):
        out.append("design")
    if _needs_die(ln) and not die_done(ln):
        out.append("die")
    return out


def line_tags(o: SalesOrder, ln: SalesOrderLine) -> list[str]:
    """발주서 라인 태그 (저장하지 않고 계산): 'due'(미확정 납기), 'design', 'die', 'released'.
    등록 상태 발주서에는 붙이지 않는다."""
    if o.status != "confirmed" or ln.status == "cancelled":
        return []
    if ln.released_at is not None:
        return ["released"]
    tags = line_waiting(ln)
    if _top(o, ln).due_confirmed_at is None and not bought_product(ln):
        tags.insert(0, "due")
    return tags


# ---------------------------------------------------------------- 발주서 단계 (12/15, 3.10 다음)

ORDER_STEPS = {1: "1차 확정", 2: "디자인 확정", 3: "목형 확정", 4: "납기 확정", 5: "생산 확정"}


@dataclass
class OrderStep:
    """발주서 단계 하나: 해당 라인과 끝난 라인 (1차 확정은 발주서 하나)."""

    no: int
    label: str
    lines: list[SalesOrderLine]
    done: list[SalesOrderLine]
    complete: bool

    @property
    def count(self) -> str:
        return f"{len(self.done)}/{len(self.lines)}" if self.lines else ""


def order_steps(o: SalesOrder) -> list[OrderStep]:
    """발주서 진행 단계: 1차 확정 → 디자인 확정(디자인실) → 목형 확정(목형실 판 구성 확정)
    → 납기 확정(영업, 라인별) → 생산 확정(스케줄잡). 라인 기준은 납기 확정·생산 확정 규칙과 같다."""
    act = _active(o)
    confirmed = o.status == "confirmed"
    made = [ln for ln in act if not bought_product(ln)]
    groups = [
        (2, [ln for ln in act if _needs_design(ln)], design_done),
        (3, [ln for ln in act if _needs_die(ln)], die_done),
        (
            4,
            [ln for ln in made if ln.parent_line_id is None],
            lambda ln: ln.due_confirmed_at is not None,
        ),
        (5, made, lambda ln: ln.released_at is not None),
    ]
    steps = [OrderStep(1, ORDER_STEPS[1], [], [], confirmed)]
    for no, lines, ok in groups:
        done = [ln for ln in lines if ok(ln)]
        steps.append(
            OrderStep(no, ORDER_STEPS[no], lines, done, confirmed and len(done) == len(lines))
        )
    return steps


def order_step_now(steps: list[OrderStep]) -> int | None:
    """지금 할 단계: 끝나지 않은 첫 단계 (모두 끝났으면 None)."""
    return next((s.no for s in steps if not s.complete), None)


def due_ready(o: SalesOrder, ln: SalesOrderLine) -> bool:
    """이 라인의 납기를 지금 확정할 수 있는가 (디자인·목형 확정 끝, 아직 납기 미확정)."""
    return (
        o.status == "confirmed"
        and ln.status != "cancelled"
        and ln.parent_line_id is None
        and ln.released_at is None
        and ln.due_confirmed_at is None
        and not bought_product(ln)
        and not any(line_waiting(x) for x in _unit_lines(o, ln))
    )


def _unit_lines(o: SalesOrder, ln: SalesOrderLine) -> list[SalesOrderLine]:
    """납기를 함께 확정하는 라인: 이 라인과 그 구성품."""
    return [ln] + [c for c in _active(o) if c.parent_line_id == ln.id]


# ---------------------------------------------------------------- 견적품 코드 (12/15, 3.9 R4)


def code_choice_options(db: Session, item: Item) -> list[tuple[str, str]]:
    """견적품에 붙일 코드 후보: 새 품목코드, (원래 품목·같은 이름 품목의) 리비전·그대로."""
    opts = [("new", "새 품목코드")]
    cands: list[Item] = []
    if item.revision_of_id and (src := db.get(Item, item.revision_of_id)) is not None:
        cands.append(src)
    cands += [
        it
        for it in db.scalars(
            select(Item)
            .where(
                Item.customer_id == item.customer_id,
                Item.category == item.category,
                Item.name == item.name,
                Item.status != "quote",
                Item.serial.is_not(None),
                Item.is_active.is_(True),
            )
            .order_by(Item.code)
        )
        if it not in cands
    ]
    for c in cands:
        opts += [(f"rev:{c.id}", f"{c.code}의 리비전"), (f"same:{c.id}", f"{c.code} 그대로")]
    return opts


def default_code_choice(db: Session, item: Item) -> str:
    """사양 변경 견적품: 바꾼 게 없으면 원래 품목 그대로, 있으면 그 리비전. 새 제품은 새 코드."""
    if item.revision_of_id and (src := db.get(Item, item.revision_of_id)) is not None:
        return f"same:{src.id}" if md.same_spec(db, item, src) else f"rev:{src.id}"
    return "new"


def _recode_designs(db: Session, item: Item) -> None:
    """견적 단계 디자인(시안)의 번호를 정식 품목코드로 다시 붙인다 (3.9 R1)."""
    fmt = numbering.get_format(db, "design")
    for d in db.scalars(select(Design).where(Design.item_id == item.id)):
        d.code = numbering.render(fmt, item_code=item.code, vendor=d.vendor_ver, edit=d.edit_ver)


def code_quote_items(
    db: Session, o: SalesOrder, choices: dict[int, str] | None = None
) -> list[str]:
    """발주서 1차 확정 때 견적품에 코드를 붙인다. choices =
    {견적품 id: new | rev:<id> | same:<id>}.
    고르지 않으면 default_code_choice. 바뀐 내용(임시 코드 → 코드)을 돌려준다."""
    done: dict[int, Item] = {}
    out: list[str] = []
    for ln in _active(o):
        it = ln.item
        if it.status != "quote":
            continue
        if it.id in done:
            ln.item = done[it.id]
            if ln.layout_id is None and ln.item.base_layout_id:
                ln.layout_id = ln.item.base_layout_id
            continue
        choice = (choices or {}).get(it.id) or default_code_choice(db, it)
        kind, _, target_id = choice.partition(":")
        target = db.get(Item, int(target_id)) if target_id.isdigit() else None
        if kind in ("same", "rev") and (
            target is None or target.customer_id != it.customer_id or target.status == "quote"
        ):
            raise BusinessError(f"{it.code}에 붙일 품목을 찾을 수 없어요.")
        if kind == "same":
            assert target is not None
            it.is_active = False  # 견적품은 이력으로 남긴다
            audit.record(db, "same", "item", it.id, summary=f"{it.code} → {target.code} 그대로")
            out.append(f"{it.code} → {target.code} (그대로)")
            done[it.id] = target
            ln.item = target
            _same_plate(db, ln, it, target)
        elif kind in ("new", "rev"):
            temp = md.code_quote_item(db, it, target if kind == "rev" else None)
            _recode_designs(db, it)
            out.append(f"{temp} → {it.code}" + (" (리비전)" if kind == "rev" else ""))
            done[it.id] = it
        else:
            raise BusinessError(f"{it.code}의 코드 고르기를 알 수 없어요.")
    db.flush()
    return out


def _same_plate(db: Session, ln: SalesOrderLine, it: Item, target: Item) -> None:
    """견적품을 기존 제품 그대로 붙일 때의 판 (12/24): 견적 판의 견적품 자리를 그 제품으로 바꾼다.
    독판이고 판 사양이 제품의 판과 같으면 제품의 판을 그대로 쓰고, 다르면(원지·원단 등)
    견적 판이 그 제품의 새 기준 판이 된다 (제품 코드는 그대로, 판은 새 버전)."""
    qp = ln.layout or it.plate
    if qp is None:
        ln.layout_id = target.base_layout_id
        return
    for ll in qp.lines:
        if ll.item_id == it.id:
            ll.item_id = target.id
    if it.base_layout_id == qp.id:
        it.base_layout_id = None
    db.flush()
    solo = all(ll.item_id == target.id for ll in qp.lines)
    if solo and qp.id != target.base_layout_id and md.same_plate_spec(db, qp, target.plate):
        ln.layout_id = target.base_layout_id
        db.flush()
        if not md.plate_users(db, qp.id) and not md.plate_used(db, qp):
            qp.status = "stopped"
        return
    ln.layout_id = qp.id
    if not md.same_plate_spec(db, qp, target.plate):
        md.set_base_plate(db, target, qp)
    db.flush()


def confirm_order(
    db: Session, o: SalesOrder, choices: dict[int, str] | None = None
) -> list[SalesOrderLine]:
    """발주서 확정 (12/31 흐름 개편 4-1). 디자인·목형이 덜 됐어도 확정하고, 납기는 바로 확정한다.
    할 일(디자인·목형 의뢰, 원지·원단 발주서 초안, 생산 오더)을 만든다 (order_tasks).
    Job은 생산관리가 생산 오더를 확인할 때. 납기까지 확정한 라인을 돌려준다."""
    if o.status != "draft":
        raise BusinessError("등록 상태 발주서만 확정할 수 있어요.")
    lines = _active(o)
    if not lines:
        raise BusinessError("발주서 품목이 없어요.")
    if any(ln.parent_line_id is None and not (ln.due_date or o.due_date) for ln in lines):
        raise BusinessError("납기를 넣은 뒤 확정해 주세요.", "발주서 납기나 줄 납기를 넣어 주세요.")
    coded = code_quote_items(db, o, choices)  # 견적품 → 정식 코드 (3.9)
    for ln in lines:
        md.confirm_item_on_order(db, ln.item)  # 품목 확정 = 발주서 1차 확정 (3.9 R4)
    o.status = "confirmed"
    o.confirmed_at = clock.now()
    o.confirmed_by = current_actor().user_id
    for ln in lines:
        ln.status = "confirmed"
        ln.item.last_order_date = o.order_date
    auto: list[SalesOrderLine] = []
    for ln in lines:
        if bought_product(ln):  # 구매품은 납기 확정 단계가 없다: 1차 확정 때 납기가 첫 약속
            _keep_first_due(o, ln)
            continue
        if ln.parent_line_id is not None:
            continue
        _set_due(o, _unit_lines(o, ln))  # 납기 = 발주서 납기로 바로 확정 (12/31, 4-1)
        auto.append(ln)
    from app.domain.sales import order_tasks  # 순환 참조 피하기

    made = order_tasks.make(db, o)  # 디자인·목형 의뢰, 원지·원단 발주서, 생산 오더
    audit.record(
        db,
        "confirm",
        "sales_order",
        o.id,
        summary=f"{o.code} 확정"
        + (f", 코드 {', '.join(coded)}" if coded else "")
        + (f", {', '.join(made)}" if made else ""),
    )
    return auto


def _keep_first_due(o: SalesOrder, ln: SalesOrderLine) -> None:
    """처음 확정한 납기를 남긴다 (12/21). 이미 있으면 그대로."""
    if ln.first_due_date is None:
        ln.first_due_date = ln.due_date or _top(o, ln).due_date or o.due_date


def _set_due(o: SalesOrder, lines: list[SalesOrderLine]) -> None:
    now, me = clock.now(), current_actor().user_id
    for x in lines:
        _keep_first_due(o, x)
        x.due_confirmed_at, x.due_confirmed_by = now, me
        x.release_block = None


def confirm_due(db: Session, o: SalesOrder, ln: SalesOrderLine) -> None:
    """납기 최종 확정 (담당 영업, 라인별). 디자인·목형이 확정돼 있어야 한다 (변경 검토 3.1)."""
    if o.status != "confirmed":
        raise BusinessError("1차 확정한 발주서에서 납기를 확정해요.")
    if ln.parent_line_id is not None:
        raise BusinessError("구성품은 상위 품목과 함께 납기를 확정해요.")
    if ln.status == "cancelled" or ln.released_at is not None:
        raise BusinessError("생산 확정 전 라인만 납기를 확정해요.")
    if bought_product(ln):
        raise BusinessError("구매 품목은 납기 확정·생산 확정 대상이 아니에요.")
    if not (ln.due_date or o.due_date):
        raise BusinessError("납기를 먼저 넣어 주세요.")
    unit = _unit_lines(o, ln)
    waiting = sorted({w for x in unit for w in line_waiting(x)})
    if waiting:
        labels = {"design": "디자인", "die": "목형(판 구성)"}
        raise BusinessError(
            f"{' · '.join(labels[w] for w in waiting)} 확정 전이라 납기를 확정할 수 없어요.",
            "디자인 컨펌과 목형실 판 구성 확정이 끝나면 다시 해 주세요.",
        )
    _set_due(o, unit)
    audit.record(
        db,
        "due_confirm",
        "sales_order",
        o.id,
        summary=f"{o.code} {ln.item.code} 납기 {ln.due_date or o.due_date} 최종 확정",
    )


def reset_due(db: Session, lines: list[SalesOrderLine], why: str) -> list[SalesOrderLine]:
    """생산 확정 전에 디자인·목형이 바뀌면 납기 확정을 되돌린다 (변경 검토 3.1)."""
    out = []
    for ln in lines:
        if ln.released_at is not None:
            continue
        o = db.get(SalesOrder, ln.order_id)
        assert o is not None
        top = _top(o, ln)
        for x in _unit_lines(o, top):
            if x.due_confirmed_at is not None:
                x.due_confirmed_at = x.due_confirmed_by = None
                x.due_ready_notified_at = None
                out.append(x)
    for o_id in {ln.order_id for ln in out}:
        codes = ", ".join(x.item.code for x in out if x.order_id == o_id)
        audit.record(
            db, "due_reset", "sales_order", o_id, summary=f"납기 확정 해제 ({why}): {codes}"
        )
    return out


def notify_due_ready(
    db: Session, *, item_id: int | None = None, layout_id: int | None = None
) -> int:
    """디자인·목형이 모두 확정되고 납기 확정 전인 라인 → 담당 영업(1차 확정자)에 한 번 알린다."""
    q = (
        select(SalesOrderLine)
        .join(SalesOrder)
        .where(
            SalesOrder.status == "confirmed",
            SalesOrderLine.status == "confirmed",
            SalesOrderLine.parent_line_id.is_(None),
            SalesOrderLine.released_at.is_(None),
            SalesOrderLine.due_confirmed_at.is_(None),
            SalesOrderLine.due_ready_notified_at.is_(None),
        )
    )
    # 구성품 라인으로 걸려도 상위 라인을 본다 (같은 발주서의 그 품목·판 구성 라인이 있는 고객
    # 발주)
    touched = select(SalesOrderLine.order_id)
    if item_id is not None:
        touched = touched.where(SalesOrderLine.item_id == item_id)
    if layout_id is not None:
        touched = touched.where(SalesOrderLine.layout_id == layout_id)
    if item_id is not None or layout_id is not None:
        q = q.where(SalesOrderLine.order_id.in_(touched))
    n = 0
    for ln in db.scalars(q):
        o = db.get(SalesOrder, ln.order_id)
        assert o is not None
        if bought_product(ln) or any(line_waiting(x) for x in _unit_lines(o, ln)):
            continue
        ln.due_ready_notified_at = clock.now()
        if o.confirmed_by:
            notify.notify(
                db,
                "order.due_ready",
                f"납기 최종 확정 필요: {o.code} {ln.item.code}",
                body=(
                    "디자인·목형이 모두 확정됐어요. "
                    "납기를 확정하면 다음 생산 확정 때 생산으로 내려가요."
                ),
                link=f"/sales/orders/{o.id}",
                entity="sales_order",
                entity_id=o.id,
                user_ids=[o.confirmed_by],
            )
        n += 1
    return n


# 발주서 전체 취소 (12/18): 영향 미리 보기 (생산 쪽 훅이 채운다), 취소 뒤 정리
CANCEL_IMPACT_HOOKS: list[Callable[[Session, SalesOrder], list[str]]] = []
ORDER_CANCEL_HOOKS: list[Callable[[Session, SalesOrder, str | None], list[str]]] = []


def order_released(o: SalesOrder) -> bool:
    """생산 확정한 라인이 있나 → 전체 취소는 생산리더 승인."""
    return o.status == "confirmed" and any(
        ln.released_at and ln.status != "cancelled" for ln in o.lines
    )


def cancel_blocks(db: Session, o: SalesOrder) -> list[str]:
    """전체 취소를 막는 것: 출하한 라인 (→ 부족 마감 후 남은 라인 취소)."""
    from app.domain.shipping import service as shipping

    out = []
    for ln in o.lines:
        if ln.demand_kind != "order" or ln.status == "cancelled":
            continue
        got = shipping.shipped_qty(db, ln.id)
        if got > 0:
            out.append(
                f"{ln.item.name}: 출하 {got:,.0f} / {ln.qty:,.0f}개 — 매출이 확정돼 "
                "취소할 수 없어요. 이 라인은 [부족 마감]하고 남은 라인만 취소해 주세요."
            )
    return out


def cancel_impact(db: Session, o: SalesOrder) -> list[str]:
    """전체 취소하면 일어나는 일 (확인 팝업·승인 화면·영업리더 알림)."""
    out: list[str] = []
    for hook in CANCEL_IMPACT_HOOKS:
        out += hook(db, o)
    return out


def _quote_back(db: Session, o: SalesOrder) -> None:
    """전환한 발주서를 모두 취소하면 견적(새 구조: 견적 안)을 「확정」으로 되돌린다."""
    q = o.quote
    if q is None or q.status != "won" or not q.options:
        return
    alive = db.scalar(
        select(SalesOrder.id).where(
            SalesOrder.quote_id == q.id, SalesOrder.status != "cancelled", SalesOrder.id != o.id
        )
    )
    if alive is None:
        q.status = "confirmed"
        audit.record(db, "unconvert", "quote", q.id, summary=f"{q.code} ← {o.code} 취소")


def cancel_order(
    db: Session, o: SalesOrder, reason: str | None = None, *, approved: bool = False
) -> list[str]:
    """발주서 취소. 확정 뒤면 Job 취소·편성 해제·판 폐기·외주 취소까지 (훅), 처리 내용을
    돌려준다. 생산 확정한 라인이 있으면 생산리더 승인 뒤 (12/18), 출하한 라인이 있으면 막는다.
    견적에서 전환한 발주서면 견적은 다시 「확정」으로 (12/31): 다시 전환하거나 다시 작성한다."""
    if o.status == "cancelled":
        return []
    if order_released(o) and not approved:
        raise BusinessError(
            "생산 확정한 라인이 있어 발주서 전체 취소는 생산리더 승인을 거쳐요.",
            "[발주서 취소]에서 영향을 확인하고 취소 요청을 보내 주세요.",
        )
    if blocks := cancel_blocks(db, o):
        raise BusinessError(blocks[0])
    was_confirmed = o.status == "confirmed"
    o.status = "cancelled"
    for ln in o.lines:
        ln.status = "cancelled"
    audit.record(db, "cancel", "sales_order", o.id, summary=f"{o.code} {reason or ''}".strip())
    _quote_back(db, o)
    out: list[str] = []
    if was_confirmed:
        for hook in LINE_CANCEL_HOOKS:
            out += hook(db, list(o.lines), reason or f"{o.code} 발주서 취소")
    for order_hook in ORDER_CANCEL_HOOKS:
        out += order_hook(db, o, reason)
    return out


# ---------------------------------------------------------------- 목록·위험


def order_flags(db: Session, o: SalesOrder, today: date | None = None) -> list[str]:
    """목록 표시: 'risk'(납기 임박·미확정), 'design'(컨펌 대기 디자인), 'hold'(보류)."""
    today = today or clock.today()
    out: list[str] = []
    if (
        o.status == "draft"
        and o.due_date
        and o.due_date <= today + timedelta(days=setting.get(db, setting.ORDER_RISK_DAYS))
    ):
        out.append("risk")
    lines = _active(o)
    if any(not design_ready(ln) for ln in lines if ln.supply != "buy"):
        out.append("design")
    tags = {t for ln in lines for t in line_tags(o, ln)}
    if "die" in tags:
        out.append("die")
    if "due" in tags:
        out.append("due")
    if any(ln.on_hold for ln in lines):
        out.append("hold")
    for check in ORDER_FLAG_CHECKS:  # M3: 확약 입고일로 본 납기 위험 (14.4)
        out += [f for f in check(db, o) if f not in out]
    return out


def order_total(o: SalesOrder) -> Decimal:
    return sum((ln.amount for ln in _active(o)), Decimal(0))


def open_orders_using(db: Session, item_id: int) -> list[str]:
    """진행 중(등록·확정) 발주서에서 이 품목을 쓰는 고객
    발주 번호 (J46 기준정보 변경 영향 경고)."""
    return list(
        db.scalars(
            select(SalesOrder.code)
            .join(SalesOrderLine)
            .where(
                SalesOrderLine.item_id == item_id,
                SalesOrder.status.in_(("draft", "confirmed")),
                SalesOrderLine.status.notin_(("shipped", "cancelled")),
            )
            .distinct()
            .order_by(SalesOrder.code)
        )
    )


@dataclass
class SalesTodo:
    designs_waiting: list[Design]
    orders_to_confirm: list[SalesOrder]
    held_lines: list[SalesOrderLine]


def todo(db: Session, limit: int = 50) -> SalesTodo:
    return SalesTodo(
        designs_waiting=list(
            db.scalars(
                select(Design)
                .where(Design.status.in_(rules.DESIGN_OPEN))
                .order_by(Design.due_date.nulls_last(), Design.id)
                .limit(limit)
            )
        ),
        orders_to_confirm=list(
            db.scalars(
                select(SalesOrder)
                .where(SalesOrder.status == "draft")
                .order_by(SalesOrder.due_date.nulls_last(), SalesOrder.id)
                .limit(limit)
            ).unique()
        ),
        held_lines=list(
            db.scalars(select(SalesOrderLine).where(SalesOrderLine.on_hold.is_(True)).limit(limit))
        ),
    )


def request_layout_id(db: Session, q: Quote, item_id: int) -> int | None:
    """견적의 디자인 의뢰에 붙은 이 제품의 판 구성 (독판 제품은 견적 줄에 붙이지 않는다).
    확정된 것 먼저, 중지 빼고."""
    return db.scalar(
        select(Layout.id)
        .join(DesignRequest, DesignRequest.id == Layout.request_id)
        .join(LayoutLine, LayoutLine.layout_id == Layout.id)
        .where(
            DesignRequest.quote_id == q.id,
            LayoutLine.item_id == item_id,
            Layout.status != "stopped",
        )
        .order_by((Layout.status == "confirmed").desc(), Layout.id.desc())
        .limit(1)
    )


def attach_layout_to_orders(db: Session, lay: Layout) -> list[SalesOrderLine]:
    """확정된 판 구성을 판 구성 없는 발주서 줄에 붙인다 (12/16, 디자인 컨펌 때와 같은 방식).
    같은 고객, 그 판 구성에 든 제품, 생산 확정 전, 등록·1차 확정 발주서만."""
    item_ids = [ln.item_id for ln in lay.lines]
    if not item_ids:
        return []
    lines = list(
        db.scalars(
            select(SalesOrderLine)
            .join(SalesOrder)
            .where(
                SalesOrder.customer_id == lay.customer_id,
                SalesOrderLine.item_id.in_(item_ids),
                SalesOrderLine.layout_id.is_(None),
                SalesOrderLine.released_at.is_(None),
                SalesOrderLine.status != "cancelled",
                SalesOrder.status.in_(("draft", "confirmed")),
            )
        )
    )
    for ln in lines:
        ln.layout = lay  # 관계로 넣어야 이미 읽은 줄에도 바로 보인다
        audit.record(
            db, "layout", "sales_order", ln.order_id, summary=f"{ln.item.code} 판 구성 {lay.code}"
        )
    db.flush()
    return lines


def _layout_confirmed(db: Session, lay: Layout) -> None:
    attach_layout_to_orders(db, lay)
    notify_due_ready(db, layout_id=lay.id)


if _layout_confirmed not in md.LAYOUT_CONFIRMED_HOOKS:
    md.LAYOUT_CONFIRMED_HOOKS.append(_layout_confirmed)


def _spec_confirmed(db: Session, item: Item) -> None:
    notify_due_ready(db, item_id=item.id)  # 인쇄 사양·칼사이즈 확정으로 준비됐으면 (12/18)


if _spec_confirmed not in md.SPEC_CONFIRMED_HOOKS:
    md.SPEC_CONFIRMED_HOOKS.append(_spec_confirmed)


def layout_sales_users(db: Session, lay: Layout) -> list[int]:
    """판 구성을 쓰는 영업 담당: 연결된 디자인 의뢰·견적을 만든 사람."""
    users: list[int | None] = []
    if lay.request_id:
        req = db.get(DesignRequest, lay.request_id)
        users.append(req.created_by if req else None)
    if lay.quote_id:
        q = db.get(Quote, lay.quote_id)
        users.append(q.created_by if q else None)
    return [u for u in dict.fromkeys(users) if u]


def _layout_changed(db: Session, lay: Layout, changes: list[str]) -> None:
    """목형실이 조·칼사이즈·시트를 바꿔 확정했다 → 영업이 확인 (12/15)."""
    users = layout_sales_users(db, lay)
    if users:
        notify.notify(
            db,
            "layout_changed",
            f"판 구성 {lay.code}: 목형실이 바꿨어요",
            body=", ".join(changes),
            link=f"/masterdata/layouts/{lay.id}",
            entity="layout",
            entity_id=lay.id,
            user_ids=users,
        )


def unacked_layout_changes(db: Session, q: Quote) -> list[Layout]:
    """견적 화면 알림: 이 견적·이 견적의 의뢰에 연결된 판 구성 중 영업 확인 전인 목형실 수정."""
    req_ids = select(DesignRequest.id).where(DesignRequest.quote_id == q.id)
    line_lays = [ln.layout_id for ln in q.lines if ln.layout_id]
    return list(
        db.scalars(
            select(Layout)
            .where(
                (Layout.quote_id == q.id)
                | Layout.request_id.in_(req_ids)
                | Layout.id.in_(line_lays),
                Layout.changes.is_not(None),
                Layout.changes_ack_at.is_(None),
                Layout.status != "stopped",
            )
            .order_by(Layout.id)
        )
    )


if _layout_changed not in md.LAYOUT_CHANGED_HOOKS:
    md.LAYOUT_CHANGED_HOOKS.append(_layout_changed)


# ---------------------------------------------------------------- 분할 납품 요청 (12/18)


def delivery_calls(db: Session, line_id: int) -> list[DeliveryCall]:
    return list(
        db.scalars(
            select(DeliveryCall)
            .where(DeliveryCall.order_line_id == line_id)
            .order_by(DeliveryCall.id)
        )
    )


def request_delivery(
    db: Session,
    o: SalesOrder,
    line: SalesOrderLine,
    qty: Decimal,
    due_date: date | None,
    note: str | None = None,
) -> DeliveryCall:
    """영업: 분할 납품 라인의 이번 납품을 생산에 알린다 (예: 이번에 1,000개 말일까지).
    생산관리가 그 수량으로 후공정 Lot을 만든다."""
    if not line.split_delivery or line.demand_kind != "order":
        raise BusinessError("분할 납품으로 표시한 라인만 납품 요청을 해요.")
    if o.status != "confirmed" or line.status == "cancelled":
        raise BusinessError("1차 확정한 발주서 라인만 납품 요청을 해요.")
    if qty <= 0:
        raise BusinessError("수량은 0보다 커야 해요.")
    asked = sum((c.qty for c in delivery_calls(db, line.id) if c.status != "cancelled"), Decimal(0))
    if asked + qty > line.qty:
        raise BusinessError(
            f"요청 합계가 발주서 수량을 넘어요 (요청 {asked + qty:,.0f} / 발주서 {line.qty:,.0f}).",
            "수량을 줄이거나 발주서 수량 변경을 먼저 요청해 주세요.",
        )
    call = DeliveryCall(
        order_line_id=line.id, qty=qty, due_date=due_date, note=(note or "").strip() or None
    )
    db.add(call)
    db.flush()
    when = f" {due_date:%m/%d}까지" if due_date else ""
    ids = users_with_permission(db, "production.plan.edit", explicit=True)
    if ids:
        notify.notify(
            db,
            "order.delivery_call",
            f"분할 납품 요청: {o.code} {line.item.name} {qty:,.0f}개{when}",
            body=call.note,
            link=f"/sales/orders/{o.id}?tab=jobs",
            entity="sales_order",
            entity_id=o.id,
            user_ids=ids,
        )
    audit.record(
        db, "delivery_call", "sales_order", o.id,
        summary=f"{o.code} {line.item.code} 분할 납품 요청 {qty:,.0f}{when}",
    )  # fmt: skip
    return call


def cancel_delivery_call(db: Session, call: DeliveryCall) -> None:
    if call.status != "open":
        raise BusinessError(
            "생산이 이미 Lot을 만든 요청은 취소할 수 없어요.", "생산관리에 알려 주세요."
        )
    call.status = "cancelled"
    db.flush()


# ================================================================ 부족 마감 (12/18)


def short_close_line(db: Session, o: SalesOrder, line: SalesOrderLine, reason: str) -> Decimal:
    """[부족 마감]: 고객이 덜 받기로 해 출하한 수량으로 라인을 '출하 완료'로 끝낸다.
    진행 중인 Job(보충 Job 포함)이 있으면 막는다. 모자란 수량을 돌려준다."""
    from app.domain.mes.models import PieceLot
    from app.domain.production.models import JOB_ENDED, Job, JobItem
    from app.domain.shipping import service as shipping

    reason = (reason or "").strip()
    if not reason:
        raise BusinessError("사유를 적어 주세요 (예: 고객 9,700개로 마감 합의).")
    if line.demand_kind != "order" or line.status in ("shipped", "cancelled"):
        raise BusinessError("출하가 남은 발주서 라인만 부족 마감해요.")
    shipped = shipping.shipped_qty(db, line.id)
    if shipped <= 0:
        raise BusinessError("출하한 수량이 없어요. 발주서 라인 취소를 이용해 주세요.")
    if shipping.shipped_qty(db, line.id, with_draft=True) > shipped:
        raise BusinessError("확정 전 출하 지시가 있어요. 먼저 확정하거나 취소해 주세요.")
    busy = [
        j.code
        for j in db.scalars(
            select(Job)
            .join(JobItem, JobItem.job_id == Job.id)
            .where(JobItem.order_line_id == line.id, Job.status.notin_(JOB_ENDED))
        ).unique()
    ]
    busy += [  # Split 뒤 아직 포장 전인 개체 Lot
        p.code
        for p in db.scalars(
            select(PieceLot).where(PieceLot.order_line_id == line.id, PieceLot.status == "wip")
        )
    ]
    if busy:
        raise BusinessError(
            f"진행 중인 Job이 있어요: {', '.join(busy[:3])}",
            "생산을 끝내거나 멈춘 뒤 마감해 주세요.",
        )
    short = line.qty - shipped
    line.status = "shipped"
    line.short_closed_at = clock.now()
    line.short_close_reason = reason
    audit.record(
        db, "short_close", "sales_order_line", line.id,
        summary=f"{o.code} {line.item.name} 부족 마감: {shipped:,.0f}/{line.qty:,.0f} ({reason})",
    )  # fmt: skip
    for child in o.lines:  # 같은 라인의 구성품 라인도 함께
        if child.parent_line_id == line.id and child.status not in ("shipped", "cancelled"):
            child.status = "shipped"
    db.flush()
    return short


def _plate_in_use(db: Session, lay: Layout, quote_id: int | None) -> bool:
    """판을 쓰는 곳 (12/24 판 먼저 구조): 다른 견적의 줄, 발주서 라인. quote_id 견적은 뺀다.
    Job은 생산이 따로 등록한다."""
    q = select(QuoteLine.id).where(QuoteLine.layout_id == lay.id)
    if quote_id is not None:
        q = q.where(QuoteLine.quote_id != quote_id)
    if db.scalar(q.limit(1)):
        return True
    return bool(
        db.scalar(select(SalesOrderLine.id).where(SalesOrderLine.layout_id == lay.id).limit(1))
    )


if _plate_in_use not in md.PLATE_USED_CHECKS:
    md.PLATE_USED_CHECKS.append(_plate_in_use)
