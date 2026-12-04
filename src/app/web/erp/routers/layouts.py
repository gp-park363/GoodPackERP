"""합판 구성 화면: 작성(품목·UP) → 면적·사용률 자동 계산 → 생산 확인 → 확정 (설계서 6장)."""

from typing import Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.auth.service import AuthInfo
from app.core.errors import NotFoundError
from app.domain.masterdata import permissions as perm
from app.domain.masterdata import rules
from app.domain.masterdata import service as svc
from app.domain.masterdata.models import Customer, Item, Layout, LayoutLine
from app.web.erp.masters.engine import Field, FieldErrors, display_value, parse_row
from app.web.erp.masters.specs import CUSTOMER, PRODUCT, Ref
from app.web.erp.routers.masters import field_options, flash_redirect, form_dict, require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/masterdata/layouts")

SHEET = Ref(Item, where=lambda m: m.category.in_(("P", "S")))
HEADER_FIELDS = [
    Field("customer_id", "고객", "ref", required=True, ref=CUSTOMER),
    Field("name", "합판 구성명", required=True),
    Field("layout_type", "유형", "choice", required=True, choices=rules.LAYOUT_TYPE),
    Field("sheet_item_id", "시트 자재(원지·원단)", "ref", ref=SHEET),
    Field("liner_item_id", "합지 원단", "ref", ref=SHEET, help="합지는 원지와 원단 둘 다"),
    Field("sheet_length", "시트 장(mm)", "int", required=True),
    Field("sheet_width", "시트 폭(mm)", "int", required=True),
    Field("note", "비고", "textarea"),
]
EDIT_FIELDS = HEADER_FIELDS[1:]
LINE_FIELDS = [
    Field("item_id", "품목", "ref", required=True, ref=PRODUCT),
    Field("up", "UP", "int", required=True),
]


def _layout(db: Session, layout_id: int) -> Layout:
    lay = db.get(Layout, layout_id)
    if lay is None:
        raise NotFoundError("합판 구성을 찾을 수 없어요.")
    return lay


@router.get("")
def list_layouts(
    request: Request,
    db: DB,
    q: str | None = None,
    status: str | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.VIEW)
    stmt = select(Layout).join(Customer)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                Layout.code.ilike(like),
                Layout.name.ilike(like),
                Customer.name.ilike(like),
                Customer.code.ilike(like),
            )
        )
    if status in rules.LAYOUT_STATUS:
        stmt = stmt.where(Layout.status == status)
    layouts = db.scalars(stmt.order_by(Layout.code.desc()).limit(200)).unique().all()
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    return render(
        templates,
        request,
        "layouts/list.html",
        {
            "page_title": "합판 구성",
            "layouts": layouts,
            "q": q or "",
            "status": status or "",
            "total": total,
            "rules": rules,
            "can_edit": auth.can(perm.LAYOUT_EDIT),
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
        "layouts/new.html",
        {
            "page_title": "합판 구성 작성",
            "fields": HEADER_FIELDS,
            "values": values or {"layout_type": "single"},
            "errors": errors or {},
            "options": field_options(db, HEADER_FIELDS),
        },
        status_code=status_code,
        block="form" if errors else "content",
    )


@router.get("/new")
def new_layout(request: Request, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    require_perm(auth, perm.LAYOUT_EDIT)
    return _new_page(request, db)


@router.post("/new")
def create_layout(
    request: Request,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.LAYOUT_EDIT)
    try:
        values = parse_row(db, None, data, HEADER_FIELDS, partial=False)
    except FieldErrors as e:
        return _new_page(request, db, data, e.errors, status_code=422)
    lay = svc.create_layout(db, values)
    return flash_redirect(f"/masterdata/layouts/{lay.id}", "created")


def _detail(
    request: Request,
    db: Session,
    lay: Layout,
    auth: AuthInfo,
    *,
    errors: dict[str, str] | None = None,
    line_values: dict[str, Any] | None = None,
    status_code: int = 200,
    toast: str | None = None,
) -> Response:
    return render(
        templates,
        request,
        "layouts/detail.html",
        {
            "page_title": lay.name,
            "lay": lay,
            "rules": rules,
            "warnings": svc.layout_warnings(db, lay),
            "fields": EDIT_FIELDS,
            "values": {f.name: display_value(db, f, getattr(lay, f.name)) for f in EDIT_FIELDS},
            "line_fields": LINE_FIELDS,
            "line_values": line_values or {},
            "errors": errors or {},
            "options": field_options(db, EDIT_FIELDS + LINE_FIELDS),
            "editable": lay.status == "draft" and auth.can(perm.LAYOUT_EDIT),
            "can_edit": auth.can(perm.LAYOUT_EDIT),
            "can_confirm": auth.can(perm.LAYOUT_CONFIRM),
            "sheet": db.get(Item, lay.sheet_item_id) if lay.sheet_item_id else None,
            "liner": db.get(Item, lay.liner_item_id) if lay.liner_item_id else None,
        },
        status_code=status_code,
        block="layout_body" if request.headers.get("HX-Target") == "layout-body" else "content",
        toast=toast,
    )


@router.get("/{layout_id}")
def layout_detail(
    request: Request, layout_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.VIEW)
    return _detail(request, db, _layout(db, layout_id), auth)


@router.post("/{layout_id}")
def update_layout(
    request: Request,
    layout_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.LAYOUT_EDIT)
    lay = _layout(db, layout_id)
    try:
        values = parse_row(db, None, data, EDIT_FIELDS, partial=False)
    except FieldErrors as e:
        return _detail(request, db, lay, auth, errors=e.errors, status_code=422)
    svc.update_layout(db, lay, values)
    return _detail(request, db, lay, auth, toast="저장했어요")


@router.post("/{layout_id}/lines")
def add_line(
    request: Request,
    layout_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.LAYOUT_EDIT)
    lay = _layout(db, layout_id)
    try:
        values = parse_row(db, None, data, LINE_FIELDS, partial=False)
    except FieldErrors as e:
        return _detail(request, db, lay, auth, errors=e.errors, line_values=data, status_code=422)
    svc.add_layout_line(db, lay, values["item_id"], values["up"])
    return _detail(request, db, lay, auth, toast="품목을 넣었어요")


def _line(lay: Layout, line_id: int) -> LayoutLine:
    line = next((ln for ln in lay.lines if ln.id == line_id), None)
    if line is None:
        raise NotFoundError("합판 구성 줄을 찾을 수 없어요.")
    return line


@router.post("/{layout_id}/lines/{line_id}")
def update_line(
    request: Request,
    layout_id: int,
    line_id: int,
    db: DB,
    up: int = Form(...),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.LAYOUT_EDIT)
    lay = _layout(db, layout_id)
    svc.update_layout_line(db, lay, _line(lay, line_id), up)
    return _detail(request, db, lay, auth)


@router.post("/{layout_id}/lines/{line_id}/delete")
def delete_line(
    request: Request, layout_id: int, line_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.LAYOUT_EDIT)
    lay = _layout(db, layout_id)
    svc.remove_layout_line(db, lay, _line(lay, line_id))
    return _detail(request, db, lay, auth, toast="품목을 뺐어요")


@router.post("/{layout_id}/{action}")
def transition(
    layout_id: int,
    action: str,
    db: DB,
    reason: str | None = Form(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    lay = _layout(db, layout_id)
    match action:
        case "submit":
            require_perm(auth, perm.LAYOUT_EDIT)
            svc.submit_layout(db, lay)
        case "confirm":
            require_perm(auth, perm.LAYOUT_CONFIRM)
            svc.confirm_layout(db, lay)
        case "reject":
            require_perm(auth, perm.LAYOUT_CONFIRM)
            svc.reject_layout(db, lay, reason)
        case "stop":
            require_perm(auth, perm.LAYOUT_CONFIRM)
            svc.stop_layout(db, lay)
        case "new-version":
            require_perm(auth, perm.LAYOUT_EDIT)
            new = svc.new_layout_version(db, lay)
            return flash_redirect(f"/masterdata/layouts/{new.id}", "created")
        case _:
            raise NotFoundError("없는 동작이에요.")
    return flash_redirect(f"/masterdata/layouts/{layout_id}", action)
