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
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item
from app.domain.production import die
from app.domain.production import permissions as prod_perm
from app.domain.production import rules as prod_rules
from app.domain.sales import permissions as perm
from app.domain.sales import request as svc
from app.domain.sales import rules
from app.domain.sales.models import DesignRequest, Quote, SalesOrder
from app.web.erp.masters.engine import Field, FieldErrors, parse_row
from app.web.erp.masters.specs import CUSTOMER, PRODUCT, Ref
from app.web.erp.routers.masters import field_options, flash_redirect, form_dict, require_perm
from app.web.erp.routers.reviews import review_context
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/sales/requests")

SHEET = Ref(Item, where=lambda m: m.category.in_(("P", "S")))
HEADER_FIELDS = [
    Field("title", "의뢰 제목", help="비우면 '제품명-의뢰'로 만들어요"),
    Field("due_date", "희망 납기", "date", help="고객이 원하는 납기"),
    Field("contact_name", "고객 담당자"),
    Field("note", "요청 사항", "textarea", help="원고·참고 자료 위치, 고객 요청 등"),
]
CUSTOMER_FIELD = Field("customer_id", "고객", "ref", required=True, ref=CUSTOMER)


def _header_fields(db: Session) -> list[Field]:
    """의뢰 정보 + 디자인 담당자 요청 (12/15, 후보는 디자인 작업 권한이 있는 사람)."""
    designer = Field(
        "designer_id",
        "디자인 담당자 (요청)",
        "choice",
        choices={str(i): n for i, n in svc.designer_choices(db)},
        help="비우면 디자인부가 접수할 때 정해요",
    )
    return [*HEADER_FIELDS[:3], designer, *HEADER_FIELDS[3:]]


def _new_fields(db: Session) -> list[Field]:
    return [CUSTOMER_FIELD, *_header_fields(db)]


ITEM_FIELDS = [
    Field("req_layout", "판 구성 요청", "choice", required=True, choices=rules.REQ_LAYOUT),
    Field("req_up", "예상 조", "int"),
    Field("req_sheet_item_id", "희망 시트 자재", "ref", ref=SHEET),
    Field("req_sheet_length", "시트 장(mm)", "int"),
    Field("req_sheet_width", "시트 폭(mm)", "int"),
    Field("req_liner_length", "합지 원단 장(mm)", "int"),
    Field("req_liner_width", "합지 원단 폭(mm)", "int"),
    Field("est_qty", "예상 수량", help="예: 1,000 / 3,000"),
    Field("note", "메모"),
]
PRODUCT_FIELD = Field("item_id", "제품", "ref", ref=PRODUCT)


def _item_view(ri: Any) -> dict[str, str]:
    """판 구성 요청값 보기 (12/15: 의뢰 화면은 조회만). 희망 시트 코드는 sheet_code로 따로."""
    sheet = ri.req_sheet_item
    return {
        "req_layout": rules.REQ_LAYOUT.get(ri.req_layout) or ri.req_layout,
        "req_up": f"{ri.req_up}조" if ri.req_up else "",
        "req_sheet_item_id": sheet.name if sheet else "",
        "sheet_code": sheet.code if sheet else "",
        "req_sheet_length": str(ri.req_sheet_length or ""),
        "req_sheet_width": str(ri.req_sheet_width or ""),
        "req_liner_length": str(ri.req_liner_length or ""),
        "req_liner_width": str(ri.req_liner_width or ""),
        "est_qty": ri.est_qty or "",
        "note": ri.note or "",
    }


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
        raise BusinessError("제품을 골라 주세요.")
    found = dict(db.execute(select(Item.code, Item.id).where(Item.code.in_(codes))).all())
    missing = [c for c in codes if c not in found]
    if missing:
        raise BusinessError(f"목록에 없는 제품이에요: {', '.join(missing)}")
    return [found[c] for c in codes]


# ================================================================ 목록·만들기


@router.get("")
def list_requests(
    request: Request,
    db: DB,
    q: str | None = None,
    status: str = "active",
    reviews: str = "open",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.DESIGN_VIEW)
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
            # 디자인 검토 (12/17): 따로 있던 메뉴를 여기 합쳤다
            **review_context(db, auth, reviews),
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
            "fields": _new_fields(db),
            "values": values or {},
            "errors": errors or {},
            "options": field_options(db, [*_new_fields(db), PRODUCT_FIELD]),
        },
        status_code=status_code,
    )


@router.get("/new")
def new_request(
    request: Request,
    db: DB,
    order: int | None = None,
    item: str | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """수주 품목의 '디자인 없음 · 의뢰'에서 오면 고객·제품·희망 납기를 채운다 (12/16)."""
    require_perm(auth, perm.REQUEST_EDIT)
    values: dict[str, Any] = {}
    o = db.get(SalesOrder, order) if order else None
    if o is not None:
        line = next((ln for ln in o.lines if ln.item.code == item), None)
        due = (line.due_date if line else None) or o.due_date
        values = {
            "customer_id": o.customer.code,
            "items": item or "",
            "due_date": due.isoformat() if due else "",
            "note": f"수주 {o.code} 품목 디자인",
        }
    return _new_page(request, db, values)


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
        values = parse_row(db, None, data, _new_fields(db), partial=False)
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
        values = parse_row(db, None, data, _header_fields(db), partial=False)
    except FieldErrors as e:
        raise BusinessError(" / ".join(e.errors.values())) from e
    q = db.get(Quote, quote_id)
    if q is None:
        raise NotFoundError("견적을 찾을 수 없어요.")
    req = svc.create_from_quote(db, q, _ids(form.getlist("line")), values)
    return flash_redirect(f"/sales/requests/{req.id}", "request_submit")  # 바로 접수 대기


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
            "header_fields": _header_fields(db),
            "header_values": {f.name: getattr(req, f.name) for f in _header_fields(db)},
            "designer": db.get(AppUser, req.designer_id) if req.designer_id else None,
            "item_fields": ITEM_FIELDS,
            "item_values": {ri.id: _item_view(ri) for ri in req.items},
            "options": field_options(db, [*ITEM_FIELDS, *_header_fields(db), PRODUCT_FIELD]),
            "errors": errors or {},
            "error_item": error_item,
            "designs": svc.designs_of(db, req),
            "unacked": svc.unacked(req),
            "item_unacked": {ri.id: svc.item_unacked(ri) for ri in req.items},
            "missing": svc.missing_for_submit(db, req)
            if req.status in rules.REQUEST_EDITABLE
            else [],
            "lost": svc.lost_quote(req),
            "assignee": db.get(AppUser, req.assignee_id) if req.assignee_id else None,
            "spec_label": md.spec_label,
            "box_size": md.box_size_text,
            "blank_size": md.blank_size_text,
            "active": req.status in rules.REQUEST_ACTIVE,
            "editable": req.status in rules.REQUEST_EDITABLE and auth.can(perm.REQUEST_EDIT),
            "can_edit": auth.can(perm.REQUEST_EDIT),
            "can_accept": auth.can(perm.REQUEST_ACCEPT),
            "designers": svc.designer_choices(db),
            # 판 구성·목형 (v1.4 3.5·3.8·3.11)
            "dies": die.summary_for_request(db, req),
            "briefs": {ri.id: md.item_brief(db, ri.item) for ri in req.items},
            "prod_rules": prod_rules,
            "md_rules": md_rules,
            "default_cost_option": setting.get(db, setting.DIE_COST_OPTION),
            "can_decide": auth.can(prod_perm.COST_DECIDE),
        },
        status_code=status_code,
    )


@router.get("/{request_id}")
def request_detail(
    request: Request, request_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    # 의뢰를 쓴 영업(보완 요청 알림)·목형비 결정 권한자(리더)도 링크로 연다 (12/23).
    # 목록은 디자인 조회
    require_perm(auth, perm.DESIGN_VIEW, perm.REQUEST_EDIT, prod_perm.COST_DECIDE)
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
        values = parse_row(db, None, data, _header_fields(db), partial=False)
    except FieldErrors as e:
        return _detail(request, db, req, auth, errors=e.errors, status_code=422)
    svc.update_request(db, req, values)
    return flash_redirect(f"/sales/requests/{req.id}", "saved")


@router.post("/{request_id}/link")
async def link_lines(
    request: Request, request_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.REQUEST_EDIT)
    req = _request(db, request_id)
    form = await request.form()
    svc.link_quote_lines(db, req, _ids(form.getlist("line")))
    return flash_redirect(f"/sales/requests/{req.id}", "item_added")


def _die_of(db: Session, req: DesignRequest, task_id: int) -> Any:
    task = next((t for t in die.die_tasks(db, request_id=req.id) if t.id == task_id), None)
    if task is None:
        raise NotFoundError("이 의뢰의 목형 작업이 아니에요.")
    return task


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
    designer_id: str | None = Form(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    req = _request(db, request_id)
    match action:
        case "submit":
            require_perm(auth, perm.REQUEST_EDIT)
            svc.submit(db, req)
        case "stop":  # 영업만 (디자인부는 담당자 지정·접수만, 12/15)
            require_perm(auth, perm.REQUEST_EDIT)
            svc.stop(db, req, reason)
        case "accept":
            require_perm(auth, perm.REQUEST_ACCEPT)
            svc.accept_and_start(db, req, designer_id)  # 접수 = 담당 지정 + 디자인 작업 시작
        case "start-design":  # 제품마다 디자인 작업 열고 의뢰 마침
            require_perm(auth, perm.REQUEST_ACCEPT)
            svc.start_design_work(db, req, designer_id)
        case _:
            raise NotFoundError("없는 동작이에요.")
    return flash_redirect(f"/sales/requests/{req.id}", f"request_{action}")
