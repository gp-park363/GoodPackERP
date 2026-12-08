"""수주 화면 (설계서 7·13.3).

등록(견적 전환·직접) → 라인(구성품 속지 자동) → 합판 탭 → 확정 검증 → 확정.
"""

from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core import audit, clock
from app.core.auth.permissions import DATA_PRICE
from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata.models import Customer, Item, Layout
from app.domain.material import permissions as mat_perm
from app.domain.material import preorder
from app.domain.material import service as mat
from app.domain.material.models import Requirement
from app.domain.production import permissions as prod_perm
from app.domain.production import rules as job_rules
from app.domain.production import service as prod
from app.domain.sales import permissions as perm
from app.domain.sales import rules
from app.domain.sales import service as svc
from app.domain.sales.models import Design, SalesOrder, SalesOrderLine
from app.web.erp.masters.engine import Field, FieldErrors, display_value, parse_row
from app.web.erp.masters.specs import CUSTOMER, PRODUCT, Ref
from app.web.erp.routers.masters import field_options, flash_redirect, form_dict, require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/sales/orders")

LAYOUT = Ref(Layout, where=lambda m: m.status != "stopped")
DESIGN = Ref(Design, where=lambda m: m.status != "stopped")

HEADER_FIELDS = [
    Field("customer_id", "고객", "ref", required=True, ref=CUSTOMER),
    Field("due_date", "납기", "date"),
    Field("customer_po", "고객 발주 번호"),
    Field("note", "비고", "textarea"),
]
EDIT_FIELDS = HEADER_FIELDS[1:]
ADD_LINE_FIELDS = [
    Field("item_id", "품목", "ref", required=True, ref=PRODUCT, help="박스만 넣으면 속지가 붙어요"),
    Field("qty", "수량(EA)", "decimal", required=True),
    Field("unit_price", "단가(원)", "decimal"),
    Field("due_date", "납기", "date", help="비우면 수주 납기"),
    Field("layout_id", "합판 구성", "ref", ref=LAYOUT, help="비우면 품목의 기준 합판 구성"),
    Field("design_id", "디자인 버전", "ref", ref=DESIGN, help="비우면 최신 컨펌 버전"),
    Field("plate_type", "판 종류", "choice", choices=md_rules.PLATE_TYPE, help="비우면 기본값"),
]
LINE_FIELDS = [
    Field("qty", "수량(EA)", "decimal", required=True),
    Field("unit_price", "단가(원)", "decimal"),
    Field("due_date", "납기", "date"),
    Field("layout_id", "합판 구성", "ref", ref=LAYOUT),
    Field("design_id", "디자인 버전", "ref", ref=DESIGN),
    Field("supply", "구성품 조달", "choice", choices=rules.SUPPLY, help="구성품 라인만"),
    Field("plate_type", "판 종류", "choice", choices=md_rules.PLATE_TYPE, help="소부 시작 전까지"),
]
TABS = [
    ("lines", "품목"),
    ("jobs", "합판"),
    ("check", "확정 검증"),
    ("preorder", "선발주"),
    ("history", "변경 이력"),
]
SHEET = Ref(Item, where=lambda m: m.category.in_(("P", "S")))
PREORDER_FIELDS = [
    Field("item_id", "원지·원단", "ref", required=True, ref=SHEET),
    Field("qty", "수량(매)", "decimal", required=True, help="견적 산출 시트 수 또는 직접"),
    Field("note", "비고"),
]
FLAG_LABELS = {
    "risk": "납기 위험",
    "design": "디자인 대기",
    "design_late": "컨펌 기한 지남",
    "hold": "보류",
}


def _order(db: Session, order_id: int) -> SalesOrder:
    o = db.get(SalesOrder, order_id)
    if o is None:
        raise NotFoundError("수주를 찾을 수 없어요.")
    return o


def _line(o: SalesOrder, line_id: int) -> SalesOrderLine:
    line = next((ln for ln in o.lines if ln.id == line_id), None)
    if line is None:
        raise NotFoundError("수주 라인을 찾을 수 없어요.")
    return line


@router.get("")
def list_orders(
    request: Request,
    db: DB,
    q: str | None = None,
    status: str | None = None,
    flag: str | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.VIEW)
    stmt = select(SalesOrder).join(Customer)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                SalesOrder.code.ilike(like),
                SalesOrder.customer_po.ilike(like),
                Customer.name.ilike(like),
                Customer.code.ilike(like),
            )
        )
    if status in rules.ORDER_STATUS:
        stmt = stmt.where(SalesOrder.status == status)
    elif status != "all":
        stmt = stmt.where(SalesOrder.status != "cancelled")
    orders = list(
        db.scalars(stmt.order_by(SalesOrder.due_date.nulls_last(), SalesOrder.id.desc()).limit(300))
        .unique()
        .all()
    )
    flags = {o.id: svc.order_flags(db, o) for o in orders}
    if flag in FLAG_LABELS:
        orders = [o for o in orders if flag in flags[o.id]]
    return render(
        templates,
        request,
        "sales/orders/list.html",
        {
            "page_title": "수주",
            "orders": orders,
            "q": q or "",
            "status": status or "",
            "flag": flag or "",
            "flags": flags,
            "flag_labels": FLAG_LABELS,
            "rules": rules,
            "totals": {o.id: svc.order_total(o) for o in orders},
            "can_edit": auth.can(perm.ORDER_EDIT),
            "can_price": auth.can(DATA_PRICE),
            "count": db.scalar(select(func.count()).select_from(SalesOrder)) or 0,
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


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
            "page_title": "새 수주",
            "action": "/sales/orders/new",
            "desc": "견적이 있으면 견적 화면의 '수주로 바꾸기'가 편해요. 만든 뒤 품목을 넣어요.",
            "fields": HEADER_FIELDS,
            "values": values or {},
            "errors": errors or {},
            "options": field_options(db, HEADER_FIELDS),
        },
        status_code=status_code,
        block="form" if errors else "content",
    )


@router.get("/new")
def new_order(request: Request, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    require_perm(auth, perm.ORDER_EDIT)
    return _new_page(request, db)


@router.post("/new")
def create_order(
    request: Request,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.ORDER_EDIT)
    try:
        values = parse_row(db, None, data, HEADER_FIELDS, partial=False)
    except FieldErrors as e:
        return _new_page(request, db, data, e.errors, status_code=422)
    o = svc.create_order(db, values)
    return flash_redirect(f"/sales/orders/{o.id}", "created")


def _history(db: Session, o: SalesOrder) -> list[audit.AuditLog]:
    return list(
        db.scalars(
            select(audit.AuditLog)
            .where(audit.AuditLog.entity == "sales_order", audit.AuditLog.entity_id == o.id)
            .order_by(audit.AuditLog.id.desc())
            .limit(100)
        )
    )


def _detail(
    request: Request,
    db: Session,
    o: SalesOrder,
    auth: AuthInfo,
    tab: str = "lines",
    *,
    errors: dict[str, str] | None = None,
    add_values: dict[str, Any] | None = None,
    status_code: int = 200,
    toast: str | None = None,
) -> Response:
    chk = svc.check_order(db, o, auth.can(perm.ORDER_CONDITIONAL))
    ctx: dict[str, Any] = {
        "today": clock.today(),
        "page_title": o.code,
        "o": o,
        "tab": tab if tab in dict(TABS) else "lines",
        "tabs": TABS,
        "rules": rules,
        "chk": chk,
        "flags": svc.order_flags(db, o),
        "flag_labels": FLAG_LABELS,
        "total": svc.order_total(o),
        "errors": errors or {},
        "can_edit": auth.can(perm.ORDER_EDIT),
        "can_confirm": auth.can(perm.ORDER_CONFIRM),
        "can_price": auth.can(DATA_PRICE),
        "open": o.status == "draft" and auth.can(perm.ORDER_EDIT),
    }
    if ctx["tab"] == "lines":
        lines = o.lines
        ctx["roots"] = [ln for ln in lines if ln.parent_line_id is None]
        ctx["children"] = {ln.id: [c for c in lines if c.parent_line_id == ln.id] for ln in lines}
        ctx["fields"] = EDIT_FIELDS
        ctx["values"] = {f.name: display_value(db, f, getattr(o, f.name)) for f in EDIT_FIELDS}
        ctx["add_fields"] = ADD_LINE_FIELDS
        ctx["add_values"] = add_values or {}
        ctx["line_fields"] = LINE_FIELDS
        ctx["line_values"] = {
            ln.id: {f.name: display_value(db, f, getattr(ln, f.name)) for f in LINE_FIELDS}
            for ln in lines
        }
        ctx["options"] = field_options(db, EDIT_FIELDS + ADD_LINE_FIELDS + LINE_FIELDS)
    elif ctx["tab"] == "jobs":
        ctx["jobs"] = {j.layout_id: j for j in prod.order_jobs(db, o.id)}
        ctx["job_rules"] = job_rules
    elif ctx["tab"] == "preorder":
        ctx["preorders"] = [(r, preorder.po_line_of(db, r)) for r in preorder.preorders(db, o.id)]
        ctx["suggestions"] = preorder.suggest(db, o) if o.status == "draft" else []
        ctx["pre_fields"] = PREORDER_FIELDS
        ctx["options"] = field_options(db, PREORDER_FIELDS)
        ctx["leftover_labels"] = preorder.LEFTOVER
        ctx["can_preorder"] = auth.can(mat_perm.PREORDER)
        ctx["can_leftover"] = auth.can(prod_perm.COST_DECIDE)
    elif ctx["tab"] == "history":
        ctx["logs"] = _history(db, o)
    if ctx["tab"] in ("lines", "preorder") and o.status == "draft":
        ctx["customer_stock"] = mat.customer_stock(db, o.customer_id)
    return render(
        templates,
        request,
        "sales/orders/detail.html",
        ctx,
        status_code=status_code,
        block="tab" if request.headers.get("HX-Target") == "tab" else "content",
        toast=toast,
    )


@router.get("/{order_id}")
def order_detail(
    request: Request,
    order_id: int,
    db: DB,
    tab: str = "lines",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.VIEW)
    return _detail(request, db, _order(db, order_id), auth, tab)


@router.post("/{order_id}")
def update_order(
    request: Request,
    order_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.ORDER_EDIT)
    o = _order(db, order_id)
    try:
        values = parse_row(db, None, data, EDIT_FIELDS, partial=False)
    except FieldErrors as e:
        return _detail(request, db, o, auth, errors=e.errors, status_code=422)
    svc.update_order(db, o, values)
    return _detail(request, db, o, auth, toast="저장했어요")


# ---------------------------------------------------------------- 원지·원단 선발주 (v1.4 3.10)


def _preorder(o: SalesOrder, db: Session, req_id: int) -> Requirement:
    r = db.get(Requirement, req_id)
    if r is None or r.order_id != o.id or not r.preorder:
        raise NotFoundError("선발주를 찾을 수 없어요.")
    return r


@router.post("/{order_id}/preorders")
def add_preorder(
    request: Request,
    order_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, mat_perm.PREORDER)
    o = _order(db, order_id)
    try:
        values = parse_row(db, None, data, PREORDER_FIELDS, partial=False)
    except FieldErrors as e:
        return _detail(request, db, o, auth, "preorder", errors=e.errors, status_code=422)
    preorder.create(db, o, values["item_id"], values["qty"], note=values.get("note"))
    return _detail(request, db, o, auth, "preorder", toast="선발주 발주서 초안을 만들었어요")


@router.post("/{order_id}/preorders/{req_id}/cancel")
def cancel_preorder(
    request: Request, order_id: int, req_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, mat_perm.PREORDER)
    o = _order(db, order_id)
    preorder.cancel(db, _preorder(o, db, req_id))
    return _detail(request, db, o, auth, "preorder", toast="선발주를 취소했어요")


@router.post("/{order_id}/preorders/{req_id}/leftover")
def preorder_leftover(
    request: Request,
    order_id: int,
    req_id: int,
    db: DB,
    option: str = Form(...),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, prod_perm.COST_DECIDE)
    o = _order(db, order_id)
    preorder.decide_leftover(db, _preorder(o, db, req_id), option)
    return _detail(request, db, o, auth, "preorder", toast="남는 수량 처리를 바꿨어요")


@router.post("/{order_id}/lines")
def add_line(
    request: Request,
    order_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.ORDER_EDIT)
    o = _order(db, order_id)
    try:
        values = parse_row(db, None, data, ADD_LINE_FIELDS, partial=False)
    except FieldErrors as e:
        return _detail(request, db, o, auth, errors=e.errors, add_values=data, status_code=422)
    svc.add_order_line(db, o, values)
    return _detail(request, db, o, auth, toast="품목을 넣었어요")


@router.post("/{order_id}/lines/{line_id}")
def update_line(
    request: Request,
    order_id: int,
    line_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.ORDER_EDIT)
    o = _order(db, order_id)
    line = _line(o, line_id)
    try:
        values = parse_row(db, None, data, LINE_FIELDS, partial=True)
    except FieldErrors as e:
        return _detail(request, db, o, auth, errors=e.errors, status_code=422)
    # 판 종류는 확정 뒤에도 소부 시작 전까지 바꿀 수 있다 (같은 Job 라인 같이, v1.4 3.6)
    plate_type = values.pop("plate_type", None)
    warnings: list[str] = []
    if plate_type:
        warnings += svc.set_plate_type(db, o, line, plate_type)
    if values:
        warnings += svc.update_order_line(db, o, line, values)
    return _detail(request, db, o, auth, toast=warnings[0] if warnings else "저장했어요")


@router.post("/{order_id}/lines/{line_id}/delete")
def delete_line(
    request: Request, order_id: int, line_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.ORDER_EDIT)
    o = _order(db, order_id)
    svc.delete_order_line(db, o, _line(o, line_id))
    return _detail(request, db, o, auth, toast="품목을 뺐어요")


@router.post("/{order_id}/lines/{line_id}/cancel")
def cancel_line(
    request: Request, order_id: int, line_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.ORDER_CONFIRM)
    o = _order(db, order_id)
    warnings = svc.cancel_order_line(db, o, _line(o, line_id))
    return _detail(request, db, o, auth, toast=warnings[0] if warnings else "취소했어요")


@router.post("/{order_id}/confirm")
def confirm(
    order_id: int,
    db: DB,
    overrun_reason: str | None = Form(None),
    conditional_reason: str | None = Form(None),
    design_due: str | None = Form(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.ORDER_CONFIRM)
    try:
        due = date.fromisoformat(design_due) if design_due else None
    except ValueError as e:
        raise BusinessError("컨펌 기한 날짜를 확인해 주세요.") from e
    svc.confirm_order(
        db,
        _order(db, order_id),
        overrun_reason,
        can_conditional=auth.can(perm.ORDER_CONDITIONAL),
        conditional_reason=conditional_reason,
        design_due=due,
    )
    return flash_redirect(f"/sales/orders/{order_id}?tab=jobs", "order_confirmed")


@router.post("/{order_id}/cancel")
def cancel(
    order_id: int,
    db: DB,
    reason: str | None = Form(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.ORDER_CONFIRM)
    out = svc.cancel_order(db, _order(db, order_id), reason)
    return flash_redirect(f"/sales/orders/{order_id}", "order_cancelled" if out else "cancelled")
