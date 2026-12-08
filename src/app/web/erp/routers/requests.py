"""디자인 의뢰 화면 (설계 v1.4 개정안 3.8): 견적에서 요청 / 제품에서 바로, 사양 변경 확인."""

import re
from typing import Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import setting
from app.core.auth.models import AppUser
from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import permissions as md_perm
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item, Layout, Partner
from app.domain.production import die
from app.domain.production import permissions as prod_perm
from app.domain.production import rules as prod_rules
from app.domain.sales import permissions as perm
from app.domain.sales import request as svc
from app.domain.sales import rules
from app.domain.sales.models import DesignRequest, Quote
from app.web.erp.masters.engine import Field, FieldErrors, display_value, parse_row
from app.web.erp.masters.specs import CUSTOMER, PRODUCT, Ref
from app.web.erp.routers.masters import field_options, flash_redirect, form_dict, require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/sales/requests")

SHEET = Ref(Item, where=lambda m: m.category.in_(("P", "S")))
HEADER_FIELDS = [
    Field("title", "의뢰 제목", help="예: 2027 설 선물세트"),
    Field("due_date", "희망 납기", "date", help="고객이 원하는 납기"),
    Field("contact_name", "고객 담당자"),
    Field("note", "요청 사항", "textarea", help="원고·참고 자료 위치, 고객 요청 등"),
]
NEW_FIELDS = [Field("customer_id", "고객", "ref", required=True, ref=CUSTOMER), *HEADER_FIELDS]
ITEM_FIELDS = [
    Field("req_layout", "합판 요청", "choice", required=True, choices=rules.REQ_LAYOUT),
    Field("req_up", "예상 UP", "int"),
    Field("req_sheet_item_id", "희망 시트 자재", "ref", ref=SHEET),
    Field("req_sheet_length", "시트 장(mm)", "int"),
    Field("req_sheet_width", "시트 폭(mm)", "int"),
    Field("est_qty", "예상 수량", help="예: 1,000 / 3,000"),
    Field("note", "메모"),
]
PRODUCT_FIELD = Field("item_id", "제품", "ref", ref=PRODUCT)


def _request(db: Session, request_id: int) -> DesignRequest:
    return svc.get_request(db, request_id)


def _ids(values: list[Any]) -> list[int]:
    out = []
    for v in values:
        try:
            out.append(int(v))
        except TypeError, ValueError:
            continue
    return out


def _items_by_code(db: Session, text: str) -> list[int]:
    codes = [c for c in re.split(r"[\s,]+", text or "") if c]
    if not codes:
        raise BusinessError("제품 코드를 넣어 주세요.")
    found = dict(db.execute(select(Item.code, Item.id).where(Item.code.in_(codes))).all())
    missing = [c for c in codes if c not in found]
    if missing:
        raise BusinessError(f"없는 제품 코드예요: {', '.join(missing)}")
    return [found[c] for c in codes]


# ================================================================ 목록·만들기


@router.get("")
def list_requests(
    request: Request,
    db: DB,
    q: str | None = None,
    status: str = "active",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.VIEW)
    reqs = svc.list_requests(db, q, status)
    return render(
        templates,
        request,
        "sales/requests/list.html",
        {
            "page_title": "디자인 의뢰",
            "reqs": reqs,
            "q": q or "",
            "status": status,
            "rules": rules,
            "unacked": {r.id: svc.unacked(r) for r in reqs},
            "lost": {r.id: svc.lost_quote(r) for r in reqs},
            "can_edit": auth.can(perm.REQUEST_EDIT),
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
        "sales/requests/new.html",
        {
            "page_title": "디자인 의뢰 (제품에서)",
            "fields": NEW_FIELDS,
            "values": values or {},
            "errors": errors or {},
            "options": field_options(db, [*NEW_FIELDS, PRODUCT_FIELD]),
        },
        status_code=status_code,
    )


@router.get("/new")
def new_request(request: Request, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    require_perm(auth, perm.REQUEST_EDIT)
    return _new_page(request, db)


@router.post("/new")
def create_request(
    request: Request,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """제품에서 바로 의뢰 (견적과 연결하지 않음)."""
    require_perm(auth, perm.REQUEST_EDIT)
    try:
        values = parse_row(db, None, data, NEW_FIELDS, partial=False)
    except FieldErrors as e:
        return _new_page(request, db, data, e.errors, status_code=422)
    try:
        item_ids = _items_by_code(db, data.get("items", ""))
        req = svc.create_from_items(db, values.pop("customer_id"), item_ids, values)
    except BusinessError as e:
        return _new_page(request, db, data, {"items": e.display()}, status_code=422)
    return flash_redirect(f"/sales/requests/{req.id}", "created")


@router.post("/from-quote/{quote_id}")
async def create_from_quote(
    request: Request, quote_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """견적 → 디자인 의뢰 요청 (고른 견적 줄)."""
    require_perm(auth, perm.REQUEST_EDIT)
    form = await request.form()
    data = {k: v for k, v in form.items() if k != "line" and isinstance(v, str)}
    try:
        values = parse_row(db, None, data, HEADER_FIELDS, partial=False)
    except FieldErrors as e:
        raise BusinessError(" / ".join(e.errors.values())) from e
    q = db.get(Quote, quote_id)
    if q is None:
        raise NotFoundError("견적을 찾을 수 없어요.")
    req = svc.create_from_quote(db, q, _ids(form.getlist("line")), values)
    return flash_redirect(f"/sales/requests/{req.id}", "created")


# ================================================================ 상세


def _detail(
    request: Request,
    db: Session,
    req: DesignRequest,
    auth: AuthInfo,
    *,
    errors: dict[str, str] | None = None,
    error_item: int | None = None,
    status_code: int = 200,
) -> Response:
    return render(
        templates,
        request,
        "sales/requests/detail.html",
        {
            "page_title": req.title or req.code,
            "req": req,
            "rules": rules,
            "header_fields": HEADER_FIELDS,
            "header_values": {f.name: getattr(req, f.name) for f in HEADER_FIELDS},
            "item_fields": ITEM_FIELDS,
            "item_values": {
                ri.id: {f.name: display_value(db, f, getattr(ri, f.name)) for f in ITEM_FIELDS}
                for ri in req.items
            },
            "options": field_options(db, [*ITEM_FIELDS, PRODUCT_FIELD]),
            "errors": errors or {},
            "error_item": error_item,
            "designs": svc.designs_of(db, req),
            "unacked": svc.unacked(req),
            "item_unacked": {ri.id: svc.item_unacked(ri) for ri in req.items},
            "missing": svc.missing_for_submit(db, req)
            if req.status in rules.REQUEST_EDITABLE
            else [],
            "candidates": svc.unlinked_quote_lines(db, req)
            if req.status in rules.REQUEST_ACTIVE
            else [],
            "lost": svc.lost_quote(req),
            "assignee": db.get(AppUser, req.assignee_id) if req.assignee_id else None,
            "spec_label": md.spec_label,
            "active": req.status in rules.REQUEST_ACTIVE,
            "editable": req.status in rules.REQUEST_EDITABLE and auth.can(perm.REQUEST_EDIT),
            "can_edit": auth.can(perm.REQUEST_EDIT),
            "can_accept": auth.can(perm.REQUEST_ACCEPT),
            # 합판 구성·목형 (v1.4 3.5·3.8·3.11)
            "dies": die.summary_for_request(db, req),
            "prod_rules": prod_rules,
            "md_rules": md_rules,
            "die_partners": db.scalars(
                select(Partner)
                .where(Partner.kind.in_(("outsource", "both")), Partner.is_active.is_(True))
                .order_by(Partner.code)
            ).all(),
            "default_cost_option": setting.get(db, setting.DIE_COST_OPTION),
            "can_layout": auth.can(md_perm.LAYOUT_EDIT),
            "can_die": auth.can(prod_perm.DIE_ORDER),
            "can_prep": auth.can(prod_perm.PREP_EDIT),
            "can_decide": auth.can(prod_perm.COST_DECIDE),
        },
        status_code=status_code,
    )


@router.get("/{request_id}")
def request_detail(
    request: Request, request_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.VIEW)
    return _detail(request, db, _request(db, request_id), auth)


@router.post("/{request_id}")
def update_request(
    request: Request,
    request_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.REQUEST_EDIT)
    req = _request(db, request_id)
    try:
        values = parse_row(db, None, data, HEADER_FIELDS, partial=False)
    except FieldErrors as e:
        return _detail(request, db, req, auth, errors=e.errors, status_code=422)
    svc.update_request(db, req, values)
    return flash_redirect(f"/sales/requests/{req.id}", "saved")


@router.post("/{request_id}/items")
def add_items(
    request_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.REQUEST_EDIT)
    req = _request(db, request_id)
    svc.add_items(db, req, _items_by_code(db, data.get("items", "")))
    return flash_redirect(f"/sales/requests/{req.id}", "item_added")


@router.post("/{request_id}/link")
async def link_lines(
    request: Request, request_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.REQUEST_EDIT)
    req = _request(db, request_id)
    form = await request.form()
    svc.link_quote_lines(db, req, _ids(form.getlist("line")))
    return flash_redirect(f"/sales/requests/{req.id}", "item_added")


@router.post("/{request_id}/items/{ri_id}")
def update_item(
    request: Request,
    request_id: int,
    ri_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """합판 요청값은 영업(작성)과 디자인부(검토) 모두 고칠 수 있다."""
    if not (auth.can(perm.REQUEST_EDIT) or auth.can(perm.REQUEST_ACCEPT)):
        require_perm(auth, perm.REQUEST_EDIT)
    req = _request(db, request_id)
    ri = svc.get_request_item(req, ri_id)
    try:
        values = parse_row(db, None, data, ITEM_FIELDS, partial=False)
    except FieldErrors as e:
        return _detail(request, db, req, auth, errors=e.errors, error_item=ri.id, status_code=422)
    svc.update_request_item(db, req, ri, values)
    return flash_redirect(f"/sales/requests/{req.id}", "saved")


@router.post("/{request_id}/items/{ri_id}/delete")
def remove_item(
    request_id: int, ri_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.REQUEST_EDIT)
    req = _request(db, request_id)
    svc.remove_item(db, req, svc.get_request_item(req, ri_id))
    return flash_redirect(f"/sales/requests/{req.id}", "item_removed")


@router.post("/{request_id}/items/{ri_id}/design")
def start_design(
    request_id: int, ri_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.REQUEST_ACCEPT)
    req = _request(db, request_id)
    d = svc.start_design(db, req, svc.get_request_item(req, ri_id))
    return flash_redirect(f"/sales/designs/{d.id}", "start")


# ================================================================ 합판 구성·목형


@router.post("/{request_id}/layouts")
async def create_layout(
    request: Request, request_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """의뢰 → 합판 구성 (고른 의뢰 제품, 합판 요청값으로 채움)."""
    require_perm(auth, md_perm.LAYOUT_EDIT)
    req = _request(db, request_id)
    form = await request.form()
    name = str(form.get("name") or "").strip() or None
    lay = svc.create_layout(db, req, _ids(form.getlist("ri")), name)
    return flash_redirect(f"/masterdata/layouts/{lay.id}", "created")


def _layout_of(db: Session, req: DesignRequest, layout_id: int) -> Layout:
    lay = db.get(Layout, layout_id)
    if lay is None or lay.request_id != req.id:
        raise NotFoundError("이 의뢰의 합판 구성이 아니에요.")
    return lay


def _die_of(db: Session, req: DesignRequest, task_id: int) -> Any:
    task = next((t for t in die.die_tasks(db, request_id=req.id) if t.id == task_id), None)
    if task is None:
        raise NotFoundError("이 의뢰의 목형 작업이 아니에요.")
    return task


@router.post("/{request_id}/layouts/{layout_id}/die")
def order_die(
    request_id: int,
    layout_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, prod_perm.DIE_ORDER)
    req = _request(db, request_id)
    fields = [
        Field("partner_id", "목형 업체", "ref", required=True, ref=Ref(Partner)),
        Field("cost", "목형비", "decimal"),
        Field("due_date", "입고 예정일", "date"),
        Field("note", "메모"),
    ]
    try:
        v = parse_row(db, None, data, fields, partial=False)
    except FieldErrors as e:
        raise BusinessError(" / ".join(e.errors.values())) from e
    die.order_die(
        db,
        _layout_of(db, req, layout_id),
        partner_id=v["partner_id"],
        cost=v.get("cost"),
        due_date=v.get("due_date"),
        note=v.get("note"),
    )
    return flash_redirect(f"/sales/requests/{req.id}", "die_ordered")


@router.post("/{request_id}/dies/{task_id}/done")
def die_done(
    request_id: int, task_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, prod_perm.PREP_EDIT)
    req = _request(db, request_id)
    die.complete_die(db, _die_of(db, req, task_id))
    return flash_redirect(f"/sales/requests/{req.id}", "die_done")


@router.post("/{request_id}/dies/{task_id}/cost")
def die_cost(
    request_id: int,
    task_id: int,
    db: DB,
    option: str = Form(""),
    note: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, prod_perm.COST_DECIDE)
    req = _request(db, request_id)
    die.decide_cost(db, _die_of(db, req, task_id), option or None, note)
    return flash_redirect(f"/sales/requests/{req.id}", "die_cost")


@router.post("/{request_id}/{action}")
def transition(
    request_id: int,
    action: str,
    db: DB,
    reason: str | None = Form(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    req = _request(db, request_id)
    match action:
        case "submit":
            require_perm(auth, perm.REQUEST_EDIT)
            svc.submit(db, req)
        case "stop":
            if not (auth.can(perm.REQUEST_EDIT) or auth.can(perm.REQUEST_ACCEPT)):
                require_perm(auth, perm.REQUEST_EDIT)
            svc.stop(db, req, reason)
        case "accept":
            require_perm(auth, perm.REQUEST_ACCEPT)
            svc.accept(db, req)
        case "return":
            require_perm(auth, perm.REQUEST_ACCEPT)
            svc.return_request(db, req, reason)
        case "done":
            require_perm(auth, perm.REQUEST_ACCEPT)
            svc.finish(db, req)
        case "ack":
            require_perm(auth, perm.REQUEST_ACCEPT)
            svc.acknowledge(db, req)
        case _:
            raise NotFoundError("없는 동작이에요.")
    return flash_redirect(f"/sales/requests/{req.id}", f"request_{action}")
