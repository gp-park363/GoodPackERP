"""견적 화면: 등록 → 품목(판 구성·조·배부·단가) → 수량 구간별 산출 → 제출 → 수주 전환 (설계서 13장).

12/15부터 단계로 진행: ① 고객 → ② 판·제품 → ③ 계산(제출) → ④ 디자인 의뢰 → ⑤ 수주 (?step=N).
"""

from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core import setting
from app.core.auth.permissions import DATA_PRICE
from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import dielines
from app.domain.masterdata import permissions as md_perm
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import service as md
from app.domain.masterdata.models import CodeValue, Customer, Item, Layout, Partner, Process
from app.domain.sales import permissions as perm
from app.domain.sales import prep, reorder, rules
from app.domain.sales import request as req_svc
from app.domain.sales import service as svc
from app.domain.sales.models import Design, DesignRequest, Quote, QuoteLine, SalesOrder
from app.web.erp.masters.engine import (
    Field,
    FieldErrors,
    customer_products,
    display_value,
    parse_row,
)
from app.web.erp.masters.specs import (
    CUSTOMER,
    F_GROUP_NOTES,
    PLATE_GROUP_FIELDS,
    PLATE_GROUPS,
    PRODUCT,
    Ref,
    item_fields,
    item_groups,
)
from app.web.erp.routers.layouts import plate_ctx
from app.web.erp.routers.masters import field_options, flash_redirect, form_dict, require_perm
from app.web.erp.templating import templates
from app.web.erp.ui import FRAME_HEADER
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/sales/quotes")

LAYOUT = Ref(Layout, where=lambda m: m.status != "stopped")
DESIGN = Ref(Design)

HEADER_FIELDS = [
    Field("customer_id", "고객", "ref", required=True, ref=CUSTOMER),
    Field("valid_until", "유효 기한", "date", help="비우면 설정의 유효 기간"),
    Field("margin_rate", "목표 마진율(%)", "percent", help="비우면 설정의 기본값"),
    Field("default_tiers", "수량 구간", help="제품마다 기본으로 계산할 수량. 예: 1,000 / 3,000"),
    Field("note", "비고", "textarea"),
]
EDIT_FIELDS = HEADER_FIELDS[1:]
TIERS_FIELD = Field("tiers", "수량 구간")  # 넣을 때 따로 주면 (화면은 ② 표에서 고친다)
ADD_LINE_FIELDS = [
    Field(
        "item_id",
        "품목",
        "ref",
        required=True,
        ref=PRODUCT,
        help="새 품목이면 기준정보에서 먼저 채번",
    ),
    Field("layout_id", "판 구성", "ref", ref=LAYOUT, help="비우면 품목의 기준 판 구성"),
]
LINE_FIELDS = [
    Field("up", "조", "int", required=True),
    Field("allocation_ratio", "배부 비율(%)", "percent", help="세트는 속지 몫 포함"),
    Field("sheet_price", "시트 단가(원/매)", "decimal"),
    Field("liner_price", "합지 원단 단가(원/매)", "decimal", help="원지처럼 배부 비율로 나눠요"),
    Field("spare_sheets", "여분 시트(매)", "int"),
    Field("plates", "판 수", "int", help="오프셋: 면별 도수 합"),
    Field("plate_type", "판 종류", "choice", choices=md_rules.PLATE_TYPE, help="바꾸면 판 단가도"),
    Field("plate_price", "판 단가(원)", "decimal", help="판재 + 소부"),
    Field("component_unit_cost", "구성비(원/개)", "decimal", help="구매 속지·부속품"),
    Field("design_id", "디자인 작업", "ref", ref=DESIGN),
    Field("tiers", "수량 구간"),
    Field("note", "비고"),
]


def _quote(db: Session, quote_id: int) -> Quote:
    q = db.get(Quote, quote_id)
    if q is None:
        raise NotFoundError("견적을 찾을 수 없어요.")
    return q


def _line(q: Quote, line_id: int) -> QuoteLine:
    line = next((ln for ln in q.lines if ln.id == line_id), None)
    if line is None:
        raise NotFoundError("견적 품목을 찾을 수 없어요.")
    return line


@router.get("")
def list_quotes(
    request: Request,
    db: DB,
    q: str | None = None,
    status: str | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.VIEW)
    stmt = select(Quote).join(Customer)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(Quote.code.ilike(like), Customer.name.ilike(like), Customer.code.ilike(like))
        )
    if status in rules.QUOTE_STATUS:
        stmt = stmt.where(Quote.status == status)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    quotes = db.scalars(stmt.order_by(Quote.id.desc()).limit(200)).unique().all()
    with_request = set(
        db.scalars(
            select(DesignRequest.quote_id).where(DesignRequest.quote_id.in_([x.id for x in quotes]))
        )
    )
    return render(
        templates,
        request,
        "sales/quotes/list.html",
        {
            "page_title": "견적",
            "quotes": quotes,
            "q": q or "",
            "status": status or "",
            "total": total,
            "rules": rules,
            "can_edit": auth.can(perm.QUOTE_EDIT),
            "can_price": auth.can(DATA_PRICE),
            "amounts": {x.id: _quote_amount(x) for x in quotes},
            # 견적 단계 (12/15): 지금 할 차례
            "steps_now": {x.id: svc.quote_step(x, x.id in with_request) for x in quotes},
            "step_names": svc.QUOTE_STEPS,
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


def _quote_amount(q: Quote) -> Decimal | None:
    """목록 표시: 품목별 첫 수량 구간 금액 합 (구간이 여럿이라 대표값)."""
    amounts = [ln.tiers[0].amount for ln in q.lines if ln.tiers]
    return sum(amounts, Decimal(0)) if amounts else None


def _new_page(
    request: Request,
    db: Session,
    values: dict[str, Any] | None = None,
    errors: dict[str, str] | None = None,
    status_code: int = 200,
) -> Response:
    return render(
        templates,
        request,
        "sales/new.html",
        {
            "page_title": "새 견적",
            "action": "/sales/quotes/new",
            "desc": "고객을 고르고 만들면 ② 판·제품 단계로 넘어가요. "
            "수량 구간은 제품마다 기본으로 계산할 수량이에요.",
            "fields": HEADER_FIELDS,
            "values": values or {},
            # 견적 단계 표시 (12/15): 새 견적은 ① 고객
            "quote_steps": svc.QUOTE_STEPS,
            "submit_label": "만들고 다음",
            "errors": errors or {},
            "options": field_options(db, HEADER_FIELDS),
        },
        status_code=status_code,
        block="form" if errors else "content",
    )


@router.get("/new")
def new_quote(request: Request, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    require_perm(auth, perm.QUOTE_EDIT)
    return _new_page(request, db)


@router.post("/new")
def create_quote(
    request: Request,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.QUOTE_EDIT)
    try:
        values = parse_row(db, None, data, HEADER_FIELDS, partial=False)
    except FieldErrors as e:
        return _new_page(request, db, data, e.errors, status_code=422)
    try:
        q = svc.create_quote(db, values)
    except BusinessError as e:
        return _new_page(request, db, data, {"default_tiers": e.message}, status_code=422)
    return flash_redirect(f"/sales/quotes/{q.id}?step=2", "created")


def _load_choices(db: Session, q: Quote) -> list[tuple[str, str]]:
    """[기존 판 불러오기] 후보: 이 고객의 정식 코드 판 (중지 빼고), 이 견적에서 쓰는 판은 빼고."""
    used = {ln.layout_id for ln in q.lines}
    rows = db.execute(
        select(Layout.id, Layout.code, Layout.name)
        .where(
            Layout.customer_id == q.customer_id,
            Layout.status != "stopped",
            Layout.code_pending.is_(False),
        )
        .order_by(Layout.code)
    ).all()
    return [(c, n) for i, c, n in rows if i not in used]


def _pick_choices(db: Session, q: Quote) -> list[tuple[str, str]]:
    """② 넣기 검색 하나 (12/26): 이 고객의 판(판째로)·제품(그 판으로). 값 = 판·품목 코드."""
    plates = [(c, f"판 · {n}") for c, n in _load_choices(db, q)]
    items = db.execute(
        select(Item.code, Item.name)
        .where(
            Item.customer_id == q.customer_id,
            Item.category == "F",
            Item.status != "quote",
            Item.is_active.is_(True),
        )
        .order_by(Item.code)
    ).all()
    return plates + [(c, f"제품 · {n}") for c, n in items]


# ================================================================ 견적 안 판·제품 (12/26 B)

# 견적에서 넣는 칸은 계산에 필요한 것만: 제품명·박스 규격, 새 판이면 판 정보(원지·원단·칼사이즈·
# 인쇄·코팅·후가공). 포장단위·싸바리 보드·후가공 디자인 정보·비고는 수주 1차 확정 때 품목에서
QUOTE_BOX_FIELDS = ("name", "length", "width", "height")
_F_FIELDS = {f.name: f for f in item_fields("F")}


def _product_fields(new_plate: bool, category: str = "F") -> list[Field]:
    names = set(QUOTE_BOX_FIELDS) | (PLATE_GROUP_FIELDS if new_plate else set())
    return [f for f in item_fields(category) if f.name in names]


def _product_form(
    db: Session,
    *,
    plate: Layout | None = None,
    source: Item | None = None,
    values: dict[str, Any] | None = None,
    errors: dict[str, str] | None = None,
    comp_line: QuoteLine | None = None,
) -> dict[str, Any]:
    """② 새 제품(판 카드 아래 또는 새 독판)·사양 바꾸기 양식.
    comp_line을 주면 그 제품에 붙일 새 제작 구성품 (12/28): plate = 제품 판(같은 판), 없으면 새 판
    """
    category = "I" if comp_line is not None else "F"
    fields = _product_fields(plate is None, category)
    if values is None:
        values = (
            {f.name: display_value(db, f, getattr(source, f.name, None)) for f in fields}
            if source is not None
            else {}
        )
    return {
        "plate": plate,
        "source": source,
        "groups": item_groups(category, fields),
        "values": values,
        "errors": errors or {},
        "options": field_options(db, fields),
        "plate_titles": PLATE_GROUPS,
        "group_notes": F_GROUP_NOTES,
        "comp_line": comp_line,
        "packings": md_rules.COMPONENT_PACKING,
    }


def _plate_form(
    db: Session,
    lay: Layout,
    auth: AuthInfo,
    values: dict[str, Any] | None = None,
    errors: dict[str, str] | None = None,
) -> dict[str, Any]:
    """판 카드 안 [판 사양 고치기] (12/26): 판 화면과 같은 칸(칼사이즈는 목형실)."""
    return {"lay": lay, **plate_ctx(db, lay, auth, values, errors)}


@router.get("/{quote_id}/products/new")
def product_form(
    request: Request,
    quote_id: int,
    db: DB,
    plate: int | None = None,
    copy: str | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """② [+ 제품](판 카드)·[+ 새 판]·[사양 바꾸기]: 견적 화면 안에 양식을 연다."""
    require_perm(auth, perm.QUOTE_EDIT)
    require_perm(auth, md_perm.ITEM_PERM["F"])
    q = _quote(db, quote_id)
    lay = _layout(db, plate) if plate else None
    source = None
    if copy:
        source = db.scalar(select(Item).where(Item.code == copy.split()[0].strip()))
        if source is None or source.customer_id != q.customer_id:
            raise BusinessError("사양을 바꿀 이 고객의 제품을 골라 주세요.")
    form = _product_form(db, plate=lay, source=source)
    return _detail(request, db, q, auth, step=2, product_form=form)


@router.post("/{quote_id}/products")
def create_product(
    request: Request,
    quote_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """견적품 만들기 (12/26 B): 기준정보 화면 없이 견적 안에서. 임시 코드, 견적 줄로 바로."""
    require_perm(auth, perm.QUOTE_EDIT)
    require_perm(auth, md_perm.ITEM_PERM["F"])
    q = _quote(db, quote_id)
    if q.status != "draft":
        raise BusinessError("작성 상태 견적에만 제품을 넣을 수 있어요.")
    plate_id, copy_id = str(data.get("plate_id") or ""), str(data.get("copy_from") or "")
    lay = _layout(db, int(plate_id)) if plate_id.isdigit() else None
    source = db.get(Item, int(copy_id)) if copy_id.isdigit() else None
    if source is not None and source.customer_id != q.customer_id:
        raise BusinessError(f"견적 고객({q.customer.name})의 제품만 사양 변경할 수 있어요.")
    fields = [*_product_fields(lay is None), _F_FIELDS["customer_id"], _F_FIELDS["procurement"]]
    data |= {"customer_id": q.customer.code, "procurement": "make"}
    try:
        values = parse_row(db, None, data, fields, partial=False)
        if not values.get("name"):
            raise FieldErrors({"name": "제품명을 넣어 주세요."})
        if lay is not None:
            svc.check_quote_plate(q, lay)
        item = md.create_item(
            db,
            "F",
            values,
            allow_duplicate=True,
            quote_code=q.code,
            quote_id=q.id,
            source=source,
            plate=lay,
            up=_up(str(data.get("plate_up") or "1")),
        )
        svc.add_quote_line(db, q, item.id)
        if lay is not None:
            svc.rederive_plate_lines(db, q, lay)  # 같은 판 제품의 배부 비율
    except FieldErrors as e:
        form = _product_form(db, plate=lay, source=source, values=data, errors=e.errors)
        return _detail(request, db, q, auth, step=2, status_code=422, product_form=form)
    return _detail(request, db, q, auth, toast=f"{item.name}을(를) 넣었어요", step=2)


@router.get("/{quote_id}/plates/{layout_id}/spec")
def plate_spec_form(
    request: Request,
    quote_id: int,
    layout_id: int,
    db: DB,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """판 카드 [판 사양 고치기] (12/26): 카드 안에 판 사양 칸을 연다."""
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    lay = _layout(db, layout_id)
    return _detail(request, db, q, auth, step=2, plate_form=_plate_form(db, lay, auth))


@router.post("/{quote_id}/plates/{layout_id}/spec")
def save_plate_spec(
    request: Request,
    quote_id: int,
    layout_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """판 사양 저장 (12/26): 이 견적의 견적 판만. 같은 판 제품이 함께 바뀌고 다시 계산한다."""
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    lay = _layout(db, layout_id)
    svc.check_quote_plate(q, lay)
    form = _plate_form(db, lay, auth)
    rep = form["plate_rep"]
    if rep is None or not form["can_plate"]:
        raise BusinessError("이 판의 사양을 고칠 수 없어요.")
    fields = [f for _, fs in form["plate_groups"] for f in fs]
    try:
        values = parse_row(db, None, data, fields, partial=False)
        md.update_item(db, rep, values, allow_duplicate=True, reason=None)
    except FieldErrors as e:
        form = _plate_form(db, lay, auth, data, e.errors)
        return _detail(request, db, q, auth, step=2, status_code=422, plate_form=form)
    svc.rederive_plate_lines(db, q, lay)
    for ln in q.lines:
        if ln.layout_id == lay.id:
            svc.recalc_line(db, q, ln)
    return _detail(request, db, q, auth, toast="판 사양을 저장했어요", step=2)


@router.post("/{quote_id}/pick")
def pick(
    request: Request,
    quote_id: int,
    db: DB,
    pick: str = Form(""),
    tiers: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """② 넣기 검색 하나 (12/26): 판이면 판째로(기존 판 불러오기), 제품이면 그 제품의 판으로."""
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    code = pick.split()[0].strip() if pick.strip() else ""
    lay = db.scalar(select(Layout).where(Layout.code == code)) if code else None
    if lay is not None:
        added = svc.load_plate(db, q, lay)
        return _detail(request, db, q, auth, toast=f"제품 {len(added)}개를 넣었어요", step=2)
    it = db.scalar(select(Item).where(Item.code == code)) if code else None
    if it is None:
        raise BusinessError("넣을 판이나 제품을 목록에서 골라 주세요.")
    svc.add_quote_line(db, q, it.id, None, tiers.strip() or None)
    return _detail(request, db, q, auth, toast=f"{it.name}을(를) 넣었어요", step=2)


def _component_choices(db: Session, q: Quote) -> dict[str, Any]:
    """구성품 넣기 후보: 부속품 전부 + 이 고객의 구성품(속지), 부속품 분류, 공급 거래처, 공정."""
    items = db.execute(
        select(Item.code, Item.name)
        .where(
            Item.is_active.is_(True),
            or_(
                Item.category == "A",
                (Item.category == "I") & (Item.customer_id == q.customer_id),
            ),
        )
        .order_by(Item.category, Item.name)
    ).all()
    return {
        "comp_items": [(c, n) for c, n in items],
        "a_categories": db.execute(
            select(CodeValue.code, CodeValue.name)
            .where(CodeValue.type == "a_category", CodeValue.is_active.is_(True))
            .order_by(CodeValue.sort_order, CodeValue.code)
        ).all(),
        "suppliers": db.execute(
            select(Partner.id, Partner.name)
            .where(Partner.kind.in_(md_rules.SUPPLIER_KINDS), Partner.is_active.is_(True))
            .order_by(Partner.name)
        ).all(),
        "after_split": db.execute(
            select(Process.code, Process.name)
            .where(Process.after_split.is_(True))
            .order_by(Process.code)
        ).all(),
    }


def _line_values(db: Session, line: QuoteLine) -> dict[str, Any]:
    vals = {
        f.name: display_value(db, f, getattr(line, f.name))
        for f in LINE_FIELDS
        if f.name != "tiers"
    }
    vals["tiers"] = " / ".join(f"{t.qty:,}" for t in line.tiers)
    return vals


# 견적 보기 세 가지 (12/26): 한 화면 아코디언 / 단계 탭 / 좌우 2단


def _detail(
    request: Request,
    db: Session,
    q: Quote,
    auth: AuthInfo,
    *,
    errors: dict[str, str] | None = None,
    add_values: dict[str, Any] | None = None,
    error_line: int | None = None,
    status_code: int = 200,
    toast: str | None = None,
    step: int | None = None,
    **extra: Any,
) -> Response:
    breakdown = {ln.id: [svc.quote_detail(db, q, ln, t.qty) for t in ln.tiers] for ln in q.lines}
    requests = req_svc.requests_of_quote(db, q.id)
    if step not in svc.QUOTE_STEPS:
        step = svc.quote_step(q, bool(requests))
    resp = render(
        templates,
        request,
        "sales/quotes/detail.html",
        {
            "page_title": q.code,
            "q": q,
            "rules": rules,
            "rules_md": md_rules,
            "warnings": svc.quote_warnings(db, q),
            "fields": EDIT_FIELDS,
            "values": {f.name: display_value(db, f, getattr(q, f.name)) for f in EDIT_FIELDS},
            "add_fields": ADD_LINE_FIELDS,
            "add_values": add_values or {},
            # 견적 단계 (12/15)
            "step": step,
            "steps": svc.QUOTE_STEPS,
            "steps_done": svc.quote_steps_done(q, bool(requests)),
            # 판 카드 (12/25 판 대장 3단계): 이 견적에서 고칠 수 있는 판, 옮길 곳, 불러올 판
            "plate_editable": lambda lay: svc.quote_plate_editable(q, lay),
            "move_targets": [
                lay for lay in svc.quote_layouts(db, q) if svc.quote_plate_editable(q, lay)
            ],
            "load_choices": _load_choices(db, q),
            "quote_plates": svc.quote_plates(q),
            "plate_summary": lambda lay: svc.plate_summary(db, lay),
            "tiers_default": svc.quote_tiers(db, q),
            "orders": db.scalars(
                select(SalesOrder).where(SalesOrder.quote_id == q.id).order_by(SalesOrder.id)
            ).all(),
            "line_fields": LINE_FIELDS,
            "line_values": {ln.id: _line_values(db, ln) for ln in q.lines},
            # 준비비 (12/24): 세 칸 + 참고 값(디자인부·목형·박·수지판 단가)
            "prep": prep,
            "prep_auto": prep.AUTO,
            "prep_kinds": prep.kinds(db),
            "prep_labels": prep.labels(db),
            "prep_kind_rates": prep.rates(db, prep.kinds(db)) if step == 3 else {},
            "prep_refs": {ln.id: prep.refs(db, ln.item, ln.layout) for ln in q.lines}
            if step == 3
            else {},
            "prep_rates": {k: prep.rate(db, k) for k in prep.AUTO} if step == 3 else {},
            # 재주문 (12/24): 이 고객의 직전 수주 단가를 참고로
            "last_orders": {ln.id: _last_order(db, q.customer_id, ln.item_id) for ln in q.lines}
            if step == 3
            else {},
            "errors": errors or {},
            "error_line": error_line,
            "options": field_options(db, EDIT_FIELDS + ADD_LINE_FIELDS + LINE_FIELDS)
            | {"item_id": customer_products(db, q.customer_id)},  # 고객의 제품만 (12/28)
            "breakdown": breakdown,
            "tier_price": svc.tier_price,
            "editable": q.status == "draft" and auth.can(perm.QUOTE_EDIT),
            # 기존 제품 사양 변경 후보 (12/15, 3.9): 이 고객의 정식 품목
            # 구성품·부속품 (12/24 D): 견적품 줄마다 넣고 빼기, 구매 부속품은 바로 등록
            "line_comps": svc.quote_components(db, q) if step == 2 else {},
            # 구성품 투입 공정 고르기: 제품 공정에 접착·조립이 둘 다 있으면 (12/28)
            "line_inputs": {ln.id: md.input_process_choices(db, ln.item) for ln in q.lines}
            if step == 2
            else {},
            **(_component_choices(db, q) if step == 2 else {}),
            "customer_items": db.execute(
                select(Item.code, Item.name)
                .where(
                    Item.customer_id == q.customer_id,
                    Item.category.in_(("F", "I")),
                    Item.status != "quote",
                    Item.is_active.is_(True),
                )
                .order_by(Item.code)
            ).all(),
            "can_edit": auth.can(perm.QUOTE_EDIT),
            "can_order": auth.can("sales.order.edit") and q.status in ("draft", "sent"),
            "can_price": auth.can(DATA_PRICE),
            # 디자인 의뢰 (v1.4 3.8): 이 견적의 의뢰, 줄마다 들어 있는 진행 중 의뢰
            "requests": requests,
            "line_request": {ln.id: req_svc.active_request_of(db, ln.item_id) for ln in q.lines},
            "open_request": req_svc.active_request_of_quote(db, q.id),
            "designers": req_svc.designer_choices(db),
            # 고객 담당자 (12/28): 고객 정보의 담당에서, 업무가 디자인·목형인 사람을 먼저
            "contacts": req_svc.contact_choices(db, q.customer_id) if step == 4 else [],
            "contact_default": {
                "rq": req_svc.default_contact(db, q.customer_id, "design"),
                "mr": req_svc.default_contact(db, q.customer_id, "die"),
            }
            if step == 4
            else {},
            # 목형 의뢰 (12/24 분리): 견적의 판마다 진행 중 목형 의뢰·의뢰가 필요한 까닭
            "plates": req_svc.quote_plates(q),
            "plate_request": {
                lay.id: req_svc.active_die_request_of(db, lay.id) for lay in req_svc.quote_plates(q)
            },
            "die_needed": {lay.id: req_svc.die_needed(db, lay) for lay in req_svc.quote_plates(q)},
            "open_die_request": req_svc.active_request_of_quote(db, q.id, "die"),
            "quote_dieline": dielines.of_quote(db, q.id) if step == 4 else None,
            "request_due_required": setting.get(db, setting.REQUEST_REQUIRE_DUE),
            # 목형실 수정 → 영업 확인 (12/15)
            "mold_changes": svc.unacked_layout_changes(db, q),
            "can_request": auth.can(perm.REQUEST_EDIT) and q.status in ("draft", "sent"),
            # 디자인 검토 (변경 검토 3.5): 견적 제출을 막지 않는다
            # 견적 연동 (v1.4 3.12): 산출 기준, 다시 산출 경고, 견적 차수
            "basis_label": svc.BASIS_LABEL,
            # 제출한 견적도 기준이 바뀌면 보여 준다 (12/16): 다시 작성 → 새 차수
            "stale": {
                ln.id: svc.stale_reasons(ln) if q.status in ("draft", "sent") else []
                for ln in q.lines
            },
            # 견적·디자인 함께 진행 (12/16): 머리에 디자인 상태
            "design_status": svc.quote_design_status(db, q),
            "versions": svc.quote_versions(db, q.id),
            "quote_layouts": svc.quote_layouts(db, q),
            # 원지·원단 표준 단가 (12/14): 줄마다 공급사별 시트 단가 후보
            "sheet_options": {
                ln.id: {
                    "sheet": md.sheet_price_options(db, ln.sheet_item, ln.size),
                    "liner": md.sheet_price_options(db, ln.liner_item, ln.liner_size),
                }
                for ln in q.lines
            },
            # 견적 안에서 판·제품 넣기 (12/26 B): 판 공정 한 줄, 넣기 검색 하나
            "plate_steps": lambda lay: md.plate_routing_lines(db, lay.id),
            "routing_label": md.routing_label,
            "pick_choices": _pick_choices(db, q),
            "product_form": None,
            "plate_form": None,
            **extra,
        },
        status_code=status_code,
        block="quote_body" if request.headers.get("HX-Target") == "quote-body" else "content",
        toast=toast,
    )
    if request.method == "POST" and request.headers.get("HX-Request"):
        # 저장 뒤 다른 단계를 보여 주면 주소도 그 단계로 (새로고침해도 같은 단계)
        resp.headers["HX-Replace-Url"] = f"/sales/quotes/{q.id}?step={step}"
    return resp


@router.get("/{quote_id}")
def quote_detail(
    request: Request,
    quote_id: int,
    db: DB,
    step: int | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.VIEW, perm.DESIGN_VIEW)  # 상세는 디자인 조회로도 (링크)
    return _detail(request, db, _quote(db, quote_id), auth, step=step)


@router.post("/{quote_id}")
def update_quote(
    request: Request,
    quote_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    try:
        values = parse_row(db, None, data, EDIT_FIELDS, partial=False)
    except FieldErrors as e:
        return _detail(request, db, q, auth, errors=e.errors, status_code=422, step=1)
    svc.update_quote(db, q, values)
    return _detail(request, db, q, auth, toast="저장했어요", step=2)


@router.post("/{quote_id}/lines")
def add_line(
    request: Request,
    quote_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    try:
        values = parse_row(db, None, data, [*ADD_LINE_FIELDS, TIERS_FIELD], partial=False)
    except FieldErrors as e:
        return _detail(
            request, db, q, auth, errors=e.errors, add_values=data, status_code=422, step=2
        )
    svc.add_quote_line(db, q, values["item_id"], values.get("layout_id"), values.get("tiers"))
    return _detail(request, db, q, auth, toast="제품을 넣었어요", step=2)


@router.post("/{quote_id}/lines/{line_id}")
def update_line(
    request: Request,
    quote_id: int,
    line_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    line = _line(q, line_id)
    try:
        values = parse_row(db, None, data, LINE_FIELDS, partial=False)
    except FieldErrors as e:
        return _detail(
            request, db, q, auth, errors=e.errors, error_line=line_id, status_code=422, step=3
        )
    svc.update_quote_line(db, q, line, values, values.pop("tiers", None))
    return _detail(request, db, q, auth, toast="다시 계산했어요", step=3)


def _last_order(db: Session, customer_id: int, item_id: int) -> tuple[str, Decimal] | None:
    last = reorder.last_line(db, customer_id, item_id)
    if last is None or not last.unit_price:
        return None
    o = db.get(SalesOrder, last.order_id)
    return (o.code if o else "", last.unit_price)


@router.post("/{quote_id}/lines/{line_id}/prep")
async def set_prep(
    request: Request,
    quote_id: int,
    line_id: int,
    db: DB,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """준비비 (영업, 12/24): 항목 표(12/26, 골라 더한다) + 청구 방식. [이 값 쓰기]는 한 항목만."""
    require_perm(auth, perm.QUOTE_EDIT)
    form = await request.form()
    q = _quote(db, quote_id)
    line = _line(q, line_id)
    billing = str(form.get("prep_billing") or "") or None
    rows = prep.parse_rows(form)
    data = {k: v for k, v in form.multi_items() if not hasattr(v, "read")}
    svc.set_quote_prep(db, q, line, prep.parse_fees(data), billing, rows)
    return _detail(request, db, q, auth, toast="준비비를 저장했어요", step=3)


@router.post("/{quote_id}/lines/{line_id}/delete")
def delete_line(
    request: Request, quote_id: int, line_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    svc.delete_quote_line(db, q, _line(q, line_id))
    return _detail(request, db, q, auth, toast="제품을 뺐어요", step=2)


@router.post("/{quote_id}/lines/{line_id}/components")
def add_component(
    request: Request,
    quote_id: int,
    line_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """② 제품 줄 [구성품 넣기] (12/24 D): 기존 구성품·부속품, 또는 구매 부속품을 바로 등록."""
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    line = _line(q, line_id)
    qty = _decimal(data.get("qty"), "개수")
    if qty is None or qty <= 0:
        raise BusinessError("개수를 넣어 주세요 (제품 1EA당).")
    code = str(data.get("child") or "").strip()
    new_name = str(data.get("new_name") or "").strip()
    if code:
        child = db.scalar(select(Item).where(Item.code == code))
        if child is None:
            raise BusinessError("구성품을 찾을 수 없어요.")
    elif new_name:
        sub = str(data.get("new_sub") or "").strip()
        if not sub:
            raise BusinessError("부속품 분류를 골라 주세요.")
        partner = str(data.get("new_partner") or "").strip()
        child = md.quick_accessory(
            db,
            new_name,
            sub,
            _decimal(data.get("new_price"), "단가"),
            int(partner) if partner.isdigit() else None,
        )
    else:
        raise BusinessError("구성품을 고르거나 새 부속품 이름을 넣어 주세요.")
    packing = str(data.get("packing") or "input")
    process = str(data.get("process") or "").strip() or None
    svc.add_quote_component(db, q, line, child.id, qty, packing, process)
    return _detail(request, db, q, auth, toast=f"{child.name}을(를) 넣었어요", step=2)


@router.get("/{quote_id}/lines/{line_id}/components/new")
def component_form(
    request: Request,
    quote_id: int,
    line_id: int,
    db: DB,
    plate: str = "same",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """② 제품 줄 [구성품 넣기 › 새 제작 구성품] (12/28): 같은 판(조 수) 또는 새 판(판 정보)."""
    require_perm(auth, perm.QUOTE_EDIT)
    require_perm(auth, md_perm.ITEM_PERM["I"])
    q = _quote(db, quote_id)
    line = _line(q, line_id)
    lay = svc.plate_of(line) if plate == "same" else None
    form = _product_form(db, plate=lay, comp_line=line)
    return _detail(request, db, q, auth, step=2, product_form=form)


@router.post("/{quote_id}/lines/{line_id}/components/new")
def create_component(
    request: Request,
    quote_id: int,
    line_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.QUOTE_EDIT)
    require_perm(auth, md_perm.ITEM_PERM["I"])
    q = _quote(db, quote_id)
    line = _line(q, line_id)
    same = str(data.get("plate_id") or "").isdigit()
    lay = svc.plate_of(line) if same else None
    fields = _product_fields(not same, "I")
    try:
        values = parse_row(db, None, data, fields, partial=False)
        if not values.get("name"):
            raise FieldErrors({"name": "구성품 이름을 넣어 주세요."})
        qty = _decimal(data.get("comp_qty"), "개수")
        if qty is None or qty <= 0:
            raise FieldErrors({"comp_qty": "개수를 넣어 주세요 (제품 1EA당)."})
        child = svc.create_quote_component(
            db,
            q,
            line,
            values,
            qty,
            str(data.get("comp_packing") or "input"),
            str(data.get("comp_process") or "") or None,
            same_plate=same,
            up=_up(str(data.get("plate_up") or "1")),
        )
    except FieldErrors as e:
        form = _product_form(db, plate=lay, values=data, errors=e.errors, comp_line=line)
        return _detail(request, db, q, auth, step=2, status_code=422, product_form=form)
    return _detail(request, db, q, auth, toast=f"{child.name}을(를) 넣었어요", step=2)


@router.post("/{quote_id}/lines/{line_id}/components/{comp_id}/delete")
def remove_component(
    request: Request,
    quote_id: int,
    line_id: int,
    comp_id: int,
    db: DB,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    svc.remove_quote_component(db, q, _line(q, line_id), comp_id)
    return _detail(request, db, q, auth, toast="구성품을 뺐어요", step=2)


@router.post("/{quote_id}/tiers/{tier_id}/price")
def set_price(
    request: Request,
    quote_id: int,
    tier_id: int,
    db: DB,
    price: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    tier = next((t for ln in q.lines for t in ln.tiers if t.id == tier_id), None)
    if tier is None:
        raise NotFoundError("수량 구간을 찾을 수 없어요.")
    try:
        value = Decimal(price.replace(",", "")) if price.strip() else None
    except ArithmeticError as e:
        raise BusinessError("단가는 숫자로 넣어 주세요.") from e
    svc.set_tier_price(db, q, tier, value)
    return _detail(
        request,
        db,
        q,
        auth,
        toast="단가를 바꿨어요" if value else "산출 단가로 되돌렸어요",
        step=3,
    )


@router.post("/{quote_id}/calc")
async def save_calc(
    request: Request, quote_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """③ 계산 한 번에 저장 (12/26 D): 모든 수량 구간의 견적 단가 + 제품마다 준비비 항목·청구."""
    require_perm(auth, perm.QUOTE_EDIT)
    form = await request.form()
    q = _quote(db, quote_id)
    changed = 0
    for ln in q.lines:
        rows = prep.parse_rows(form, f"l{ln.id}_")
        billing = str(form.get(f"l{ln.id}_prep_billing") or "") or None
        if rows is not None and svc.set_quote_prep(db, q, ln, None, billing, rows):
            changed += 1
    for ln in q.lines:
        for t in ln.tiers:
            key = f"price-{t.id}"
            if key not in form:
                continue
            raw = str(form.get(key) or "").replace(",", "").strip()
            try:
                value = Decimal(raw) if raw else None
            except ArithmeticError as e:
                raise BusinessError(f"{ln.item.name} {t.qty}개 단가는 숫자로 넣어 주세요.") from e
            cur = t.price_override
            if (cur is None) != (value is None) or (value is not None and cur != value):
                svc.set_tier_price(db, q, t, value)
                changed += 1
    toast = "저장했어요" if changed else "바뀐 것이 없어요"
    return _detail(request, db, q, auth, toast=toast, step=3)


@router.post("/{quote_id}/compose")
def compose(
    request: Request,
    quote_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """② 판 카드 반영 (12/15, 12/25): up-/acc-/tiers-<줄 id>, 뒤 ③으로. 판 옮기기는 따로."""
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    rows = []
    for ln in q.lines:
        up = str(data.get(f"up-{ln.id}") or "").strip()
        if up and not up.isdigit():
            raise BusinessError(f"{ln.item.name}: 조는 숫자로 넣어 주세요.")
        ll = svc.layout_line_of(ln.layout, ln.item_id)
        rows.append(
            svc.ComposeRow(
                ln.id,
                int(up) if up else ln.up,
                # 부속품 칸이 없는 줄(확정 판)은 지금 값 그대로
                accessory=data.get(f"acc-{ln.id}") == "on"
                if f"acc-shown-{ln.id}" in data
                else bool(ll and ll.is_accessory),
                tiers=str(data.get(f"tiers-{ln.id}") or "") or None,
            )
        )
    if not rows:
        raise BusinessError("제품을 먼저 넣어 주세요.")
    svc.compose_quote(db, q, rows)
    return _detail(request, db, q, auth, toast="계산했어요", step=3)


def _layout(db: Session, layout_id: Any) -> Layout:
    lay = db.get(Layout, int(layout_id)) if str(layout_id or "").isdigit() else None
    if lay is None:
        raise NotFoundError("판을 찾을 수 없어요.")
    return lay


def _decimal(value: Any, label: str) -> Decimal | None:
    text = str(value or "").replace(",", "").strip()
    if not text:
        return None
    try:
        return Decimal(text)
    except ArithmeticError:
        raise BusinessError(f"{label}은(는) 숫자로 넣어 주세요.") from None


def _up(value: Any) -> int:
    text = str(value or "1").strip()
    if not text.isdigit() or int(text) < 1:
        raise BusinessError("조는 1 이상 숫자로 넣어 주세요.")
    return int(text)


@router.post("/{quote_id}/lines/{line_id}/move")
def move_line(
    request: Request,
    quote_id: int,
    line_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """② [판 옮기기] (12/25): move-<줄 id> 또는 plate = 이 견적의 견적 판 id, new = 새 독판."""
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    line = _line(q, line_id)
    plate = str(data.get(f"move-{line_id}") or data.get("plate") or "")
    up = str(data.get("up") or "")
    if not plate:
        raise BusinessError("옮길 판을 골라 주세요.")
    target = None if plate == "new" else _layout(db, plate)
    lay = svc.move_quote_line(db, q, line, target, _up(up) if up.strip() else None)
    return _detail(request, db, q, auth, toast=f"{lay.name}(으)로 옮겼어요", step=2)


@router.post("/{quote_id}/plates/{layout_id}/seat")
def seat_item(
    request: Request,
    quote_id: int,
    layout_id: int,
    db: DB,
    item: str = Form(""),
    up: str = Form("1"),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """② 판 카드 [제품 앉히기 › 기존 제품] (12/25): 이 고객의 제품을 이 견적 판에."""
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    code = item.split()[0].strip() if item.strip() else ""
    it = db.scalar(select(Item).where(Item.code == code)) if code else None
    if it is None:
        raise BusinessError("앉힐 제품을 골라 주세요.")
    svc.seat_quote_item(db, q, _layout(db, layout_id), it.id, _up(up))
    return _detail(request, db, q, auth, toast="판에 앉혔어요", step=2)


@router.post("/{quote_id}/plates/load")
def load_plate(
    request: Request,
    quote_id: int,
    db: DB,
    plate_code: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """② [+ 기존 판 불러오기] (12/25): 이 고객의 판에 앉은 제품을 그 판 그대로."""
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    code = plate_code.split()[0].strip() if plate_code.strip() else ""
    lay = db.scalar(select(Layout).where(Layout.code == code)) if code else None
    if lay is None:
        raise BusinessError("불러올 판을 골라 주세요.")
    added = svc.load_plate(db, q, lay)
    return _detail(request, db, q, auth, toast=f"제품 {len(added)}개를 넣었어요", step=2)


@router.post("/{quote_id}/plates/{layout_id}/copy")
def copy_plate(
    request: Request,
    quote_id: int,
    layout_id: int,
    db: DB,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """② 확정 판의 [이 견적에서 새 판] (12/25): 견적 판으로 복사해 이 견적에서 고친다."""
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    new = svc.copy_plate_for_quote(db, q, _layout(db, layout_id))
    return _detail(request, db, q, auth, toast=f"견적 판 {new.code}을(를) 만들었어요", step=2)


@router.post("/{quote_id}/convert")
def convert(
    quote_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """수주 원클릭 전환: 줄마다 고른 수량 구간 (tier-<줄 id> = 구간 id, 비우면 그 줄 제외)."""
    require_perm(auth, perm.ORDER_EDIT)
    q = _quote(db, quote_id)
    selections = {
        int(k.removeprefix("tier-")): int(v)
        for k, v in data.items()
        if k.startswith("tier-") and str(v).isdigit()
    }
    order = svc.quote_to_order(db, q, selections)
    return flash_redirect(f"/sales/orders/{order.id}", "converted")


@router.post("/{quote_id}/lines/{line_id}/refresh")
def refresh_line(
    request: Request,
    quote_id: int,
    line_id: int,
    db: DB,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """다시 산출: 지금 사양·인쇄 사양·판 구성으로 (v1.4 3.12)."""
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    svc.refresh_quote_line(db, q, _line(q, line_id))
    return _detail(request, db, q, auth, toast="다시 산출했어요", step=3)


@router.post("/{quote_id}/refresh")
def refresh_all(
    request: Request, quote_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """모두 다시 산출 (12/22): 기준이 바뀐 줄만 지금 사양·인쇄 사양·판 구성으로."""
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    n = 0
    for ln in q.lines:
        if svc.stale_reasons(ln):
            svc.refresh_quote_line(db, q, ln)
            n += 1
    return _detail(request, db, q, auth, toast=f"{n}줄 다시 산출했어요", step=3)


@router.post("/{quote_id}/lines/{line_id}/sheet-price")
def apply_sheet_price(
    request: Request,
    quote_id: int,
    line_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """공급사별 시트 단가 후보 중 하나를 견적 줄에 적용 (원지·원단 표준 단가 12/14)."""
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    try:
        partner_id = int(data.get("partner_id") or 0)
    except ValueError:
        partner_id = 0
    opt = svc.apply_sheet_option(db, q, _line(q, line_id), str(data.get("which")), partner_id)
    return _detail(request, db, q, auth, toast=f"{opt.partner.name} 단가로 다시 계산했어요", step=3)


@router.get("/{quote_id}/versions/{ver_no}")
def version_compare(
    request: Request,
    quote_id: int,
    ver_no: int,
    db: DB,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.VIEW, perm.DESIGN_VIEW)  # 상세는 디자인 조회로도 (링크)
    q = _quote(db, quote_id)
    v = next((x for x in svc.quote_versions(db, q.id) if x.ver_no == ver_no), None)
    if v is None:
        raise NotFoundError("견적 차수를 찾을 수 없어요.")
    return render(
        templates,
        request,
        "sales/quotes/version.html",
        {
            "page_title": f"{q.code} {ver_no}차 비교",
            "q": q,
            "v": v,
            "rows": svc.compare_version(q, v),
        },
    )


@router.get("/{quote_id}/document")
def document(
    request: Request, quote_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """고객용 견적서 (v1.4 3.12): 제품 단가 하나 (인서트·패드·판비 포함). 내역은 사내 화면만."""
    require_perm(auth, perm.VIEW, perm.DESIGN_VIEW)  # 상세는 디자인 조회로도 (링크)
    q = _quote(db, quote_id)
    return templates.TemplateResponse(
        request,
        "sales/quotes/document.html",
        {
            "q": q,
            "tier_price": svc.tier_price,
            "rules": rules,
            "company": setting.company(db),
            # 디자인 확정 전 품목이 있으면 단서 문구 (12/16)
            "print_unsettled": svc.print_unsettled(db, q),
            "prep": prep,
            "prep_labels": prep.labels(db),
            # ③ 계산에서 오른쪽 패널로 미리 본다 (12/26): 틀 없이 본문만
            "in_panel": request.headers.get(FRAME_HEADER) == "panel",
        },
    )


@router.post("/{quote_id}/{action}")
def transition(
    quote_id: int,
    action: str,
    db: DB,
    reason: str | None = Form(None),
    lost_kind: str | None = Form(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    svc.transition_quote(db, q, action, reason, lost_kind=lost_kind)
    # 제출하면 ④ 디자인 의뢰로, 다시 작성하면 ② 판·제품으로 (12/15)
    step = {"send": "?step=4", "reopen": "?step=2"}.get(action, "")
    if action == "reopen" and any(svc.stale_reasons(ln) for ln in q.lines):
        step = "?step=3"  # 디자인·목형에서 바뀐 줄이 있으면 다시 산출할 ③ 계산으로 (12/22)
    return flash_redirect(f"/sales/quotes/{quote_id}{step}", action)
