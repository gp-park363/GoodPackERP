"""디자인·목형 의뢰 화면 (설계 v1.4 개정안 3.8, 12/24 분리): 디자인 의뢰(제품)·목형 의뢰(판).
의뢰 → 접수 → 작업 → 확정. 견적에서 요청 / 제품·판에서 바로, 사양 변경 확인."""

import json
import re
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import setting
from app.core.auth.models import AppUser
from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import dielines
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item, Layout
from app.domain.production import die
from app.domain.production import permissions as prod_perm
from app.domain.production import rules as prod_rules
from app.domain.sales import design_files as dfiles
from app.domain.sales import die_files, rules
from app.domain.sales import permissions as perm
from app.domain.sales import request as svc
from app.domain.sales.models import DesignRequest, Quote, SalesOrder
from app.web.erp.masters.engine import Field, FieldErrors, customer_products, parse_row
from app.web.erp.masters.specs import CUSTOMER, PRODUCT
from app.web.erp.routers.masters import field_options, flash_redirect, form_dict, require_perm
from app.web.erp.routers.reviews import review_context
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/sales/requests")

HEADER_FIELDS = [
    Field("title", "의뢰 제목", help="비우면 '제품명-의뢰'로 만들어요"),
    Field("due_date", "희망 납기", "date", help="고객이 원하는 납기"),
    Field(
        "contact_name",
        "고객 담당자",
        help="고객 정보의 담당에서 골라요. 비우면 업무가 디자인·목형인 담당",
    ),
    Field("note", "요청 사항", "textarea", help="원고·참고 자료 위치, 고객 요청 등"),
]
CUSTOMER_FIELD = Field("customer_id", "고객", "ref", required=True, ref=CUSTOMER)
# 칼선 의뢰 (12/29 회의): 견적에서, 견적 하나 = 칼선 하나. 견적의 박스를 골라 칼선 박스로
DIE_FIELDS = [
    Field("title", "칼선 이름", help="칼선 대장에 보이는 이름. 비우면 「첫 박스 외 n개」"),
    Field("due_date", "희망 납기", "date", help="고객이 원하는 납기"),
    Field(
        "note",
        "요청 내용",
        "textarea",
        help="박스 형태·크기·구조, 참고할 기존 칼선 등 목형실에 필요한 정보",
    ),
]
LIST_PATH = {"design": "/sales/requests", "die": "/sales/requests/die"}


def _header_fields(db: Session, kind: str = "design") -> list[Field]:
    """의뢰 정보 + 디자인 담당자 요청 (12/15, 후보는 디자인 작업 권한이 있는 사람).
    목형 의뢰는 담당자 지정이 없다 (12/24: 목형실이 접수)."""
    if kind == "die":
        return list(HEADER_FIELDS)
    designer = Field(
        "designer_id",
        "디자인 담당자 (요청)",
        "choice",
        choices={str(i): n for i, n in svc.designer_choices(db)},
        help="비우면 디자인부가 접수할 때 정해요",
    )
    return [*HEADER_FIELDS[:3], designer, *HEADER_FIELDS[3:]]


def _new_fields(db: Session, kind: str = "design") -> list[Field]:
    return [CUSTOMER_FIELD, *_header_fields(db, kind)]


PRODUCT_FIELD = Field("item_id", "제품", "ref", ref=PRODUCT)


def _accept_perm(req: DesignRequest) -> str:
    return perm.REQUEST_ACCEPT if req.kind == "design" else perm.DIE_REQUEST_ACCEPT


def _back(req: DesignRequest, key: str) -> Response:
    return flash_redirect(f"/sales/requests/{req.id}", key)


def _to_quote(request: Request, form: Any) -> bool:
    """견적 ④에서 보낸 의뢰 (12/26): 의뢰 화면으로 가지 않고 결과만 팝업, 견적을 새로 그린다."""
    return bool(request.headers.get("HX-Request") and form.get("from_quote"))


def _quote_result(
    request: Request, db: Session, auth: AuthInfo, req: DesignRequest, title: str
) -> Response:
    from app.web.erp.routers.quotes import _detail as quote_detail  # 순환 import 피하기

    q = db.get(Quote, req.quote_id)
    if q is None:
        raise NotFoundError("견적을 찾을 수 없어요.")
    db.flush()  # refresh는 저장 전 변경(의뢰 상태)을 되돌린다: flush만
    to = "디자인부" if req.kind == "design" else "목형실"
    targets = [
        f"{ri.item.name} ({ri.item.code})"
        if ri.item
        else f"{ri.dieline_set.name} ({ri.dieline_set.code})"
        for ri in req.items
        if ri.item or ri.dieline_set
    ]
    title = f"{rules.REQUEST_KIND[req.kind]}{title}"  # 디자인 의뢰를 요청했어요
    resp = quote_detail(request, db, q, auth, step=4)  # 토스트 대신 팝업 하나
    trigger = json.loads(resp.headers.get("HX-Trigger") or "{}")
    trigger["popup"] = {
        "title": title,
        "message": f"{req.code} · {rules.REQUEST_STATUS[req.status]} ({to})\n"
        + "\n".join(f"· {t}" for t in targets),
        "href": f"/sales/requests/{req.id}",
        "link": "의뢰 보기",
    }
    resp.headers["HX-Trigger"] = json.dumps(trigger)  # 헤더는 latin-1: 한글은 \u 이스케이프
    return resp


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


def _list(
    request: Request, db: Session, auth: AuthInfo, kind: str, q: str | None, status: str,
    reviews: str,
) -> Response:  # fmt: skip
    require_perm(auth, perm.DESIGN_VIEW)
    reqs = svc.list_requests(db, q, status, kind=kind)
    return render(
        templates,
        request,
        "sales/requests/list.html",
        {
            "page_title": rules.REQUEST_KIND[kind],
            "kind": kind,
            "path": LIST_PATH[kind],
            "reqs": reqs,
            "q": q or "",
            "status": status,
            "rules": rules,
            "unacked": {r.id: svc.unacked(r) for r in reqs},
            "lost": {r.id: svc.lost_quote(r) for r in reqs},
            "can_edit": auth.can(perm.REQUEST_EDIT),
            # 디자인 검토 (12/17): 따로 있던 메뉴를 디자인 의뢰에 합쳤다
            **(review_context(db, auth, reviews) if kind == "design" else {}),
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


@router.get("")
def list_requests(
    request: Request,
    db: DB,
    q: str | None = None,
    status: str = "active",
    reviews: str = "open",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    return _list(request, db, auth, "design", q, status, reviews)


@router.get("/die")
def list_die_requests(
    request: Request,
    db: DB,
    q: str | None = None,
    status: str = "active",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """칼선 의뢰 목록 → 칼선 작업 (12/29): 의뢰 받기부터 칼선 확정까지 한 메뉴.
    의뢰 상세(/sales/requests/{id})는 그대로 남는다."""
    require_perm(auth, perm.DESIGN_VIEW)
    target = "/design/dielines/work?tab=all" + (f"&q={quote(q)}" if q else "")
    return RedirectResponse(target, status_code=303)


def _new_page(
    request: Request,
    db: Session,
    values: dict[str, Any] | None = None,
    errors: dict[str, str] | None = None,
    status_code: int = 200,
    customer_id: int | None = None,
    kind: str = "design",
) -> Response:
    """순서 (12/28): 고객 → 제품 → 고객 담당자(고객 정보의 담당에서 고르기) → 나머지.
    칼선 의뢰 (12/29)도 같은 양식 + 「한 칼선에 함께 (합판)」."""
    vals = values or {}
    if customer_id is None:
        customer_id = _customer_id(db, vals.get("customer_id"))
    fields = _new_fields(db, kind)
    return render(
        templates,
        request,
        "sales/requests/new.html",
        {
            "page_title": rules.REQUEST_KIND[kind],
            "kind": kind,
            "action": "/sales/requests/new" if kind == "design" else "/sales/requests/die/new",
            "fields": fields,
            "rest_fields": [f for f in fields if f.name not in ("customer_id", "contact_name")],
            "values": vals,
            "errors": errors or {},
            "options": field_options(db, fields)
            | {"item_id": customer_products(db, customer_id)},  # 고객의 제품만 (12/28)
            **_contact_ctx(db, customer_id, vals.get("contact_name"), kind),
        },
        status_code=status_code,
    )


def _customer_id(db: Session, code: Any) -> int | None:
    from app.domain.masterdata.models import Customer

    text = str(code or "").split()[0].strip() if str(code or "").strip() else ""
    return db.scalar(select(Customer.id).where(Customer.code == text)) if text else None


def _contact_ctx(
    db: Session, customer_id: int | None, picked: Any = None, kind: str = "design"
) -> dict[str, Any]:
    """고객 담당자 고르기 (12/28): 고객 정보의 담당만. 없으면 고객 정보에서 더하고 다시 불러온다."""
    choices = svc.contact_choices(db, customer_id)
    default = str(picked or "") or svc.default_contact(db, customer_id, kind) or ""
    return {
        "contact_customer": customer_id,
        "contact_options": choices,
        "contact_value": default,
    }


@router.get("/new/contacts")
def new_request_contacts(
    request: Request,
    db: DB,
    customer_id: str = "",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """고객을 고르면 그 고객의 담당 목록과 제품 목록으로 두 칸을 다시 그린다."""
    require_perm(auth, perm.REQUEST_EDIT)
    return render(
        templates,
        request,
        "sales/requests/_contact_pick.html",
        {
            **_contact_ctx(db, cid := _customer_id(db, customer_id)),
            # 제품 고르기도 그 고객의 제품으로 다시 그린다 (oob, 12/28)
            "oob": True,
            "product_options": customer_products(db, cid),
            "items_value": "",
            "errors": {},
        },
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
    it = db.scalar(select(Item).where(Item.code == item)) if item and o is None else None
    if it is not None and it.customer is not None:  # 품목에서 (디자인 작업 [디자인 의뢰] 등)
        values = {
            "customer_id": it.customer.code,
            "items": it.code,
            "contact_name": svc.default_contact(db, it.customer_id, "design") or "",
        }
        return _new_page(request, db, values, customer_id=it.customer_id)
    if o is not None:
        line = next((ln for ln in o.lines if ln.item.code == item), None)
        due = (line.due_date if line else None) or o.due_date
        values = {
            "customer_id": o.customer.code,
            "items": item or "",
            "due_date": due.isoformat() if due else "",
            "note": f"수주 {o.code} 품목 디자인",
            "contact_name": svc.default_contact(db, o.customer_id, "design") or "",
        }
    return _new_page(request, db, values, customer_id=o.customer_id if o else None)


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


def _die_quotes(db: Session) -> list[Quote]:
    """칼선을 의뢰할 수 있는 견적: 작성·제출, 확정한 칼선·진행 중 칼선 의뢰가 없는 것."""
    rows = db.scalars(
        select(Quote).where(Quote.status.in_(("draft", "sent"))).order_by(Quote.id.desc())
    ).unique()
    return [
        q
        for q in rows
        if (ds := dielines.of_quote(db, q.id)) is None or ds.status == "draft"
        if svc.active_request_of_quote(db, q.id, "die") is None
    ][:300]


def _new_die_page(
    request: Request,
    db: Session,
    q: Quote | None,
    values: dict[str, Any] | None = None,
    errors: dict[str, str] | None = None,
    lines: list[int] | None = None,
    status_code: int = 200,
) -> Response:
    return render(
        templates,
        request,
        "sales/requests/die_new.html",
        {
            "page_title": rules.REQUEST_KIND["die"],
            "quote": q,
            "quotes": _die_quotes(db) if q is None else [],
            "dieline": dielines.of_quote(db, q.id) if q is not None else None,
            "open_request": svc.active_request_of_quote(db, q.id, "die") if q is not None else None,
            "picked": set(lines) if lines is not None else None,
            "box_size": md.box_size_text,
            "fields": DIE_FIELDS,
            "values": values or {},
            "errors": errors or {},
            "options": field_options(db, DIE_FIELDS),
            "max_mb": dfiles.max_bytes(db) // (1024 * 1024),
        },
        status_code=status_code,
    )


def _quote(db: Session, quote_id: Any) -> Quote | None:
    return db.get(Quote, int(quote_id)) if str(quote_id or "").isdigit() else None


@router.get("/die/new")
def new_die_request(
    request: Request, db: DB, quote: str | None = None, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """칼선 의뢰 (12/29 회의): 견적에서 한다. 견적을 고르면 견적의 박스가 칼선 박스가 된다
    (견적 하나 = 칼선 하나)."""
    require_perm(auth, perm.REQUEST_EDIT)
    return _new_die_page(request, db, _quote(db, quote))


@router.post("/die/new")
async def create_die_request(
    request: Request,
    db: DB,
    file: UploadFile | None = File(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """칼선 의뢰 만들기 (작성): 견적 + 고른 박스. 고객 도면을 고르면 그 칼선에 붙인다."""
    require_perm(auth, perm.REQUEST_EDIT)
    form = await request.form()
    data = {k: v for k, v in form.items() if k != "line" and isinstance(v, str)}
    lines = _ids(form.getlist("line"))
    q = _quote(db, data.get("quote_id"))
    if q is None:
        raise NotFoundError("견적을 찾을 수 없어요.")
    try:
        values = parse_row(db, None, data, DIE_FIELDS, partial=False)
    except FieldErrors as e:
        return _new_die_page(request, db, q, data, e.errors, lines, status_code=422)
    try:
        req = svc.create_dieline_request(db, q, lines, values)
        if file is not None and file.filename:
            obj = die_files.store(db, file.file, file.filename, file.content_type)
            ds = req.items[0].dieline_set
            assert ds is not None
            die_files.add(db, ds, "die_customer", obj, request_id=req.id)
    except BusinessError as e:
        return _new_die_page(request, db, q, data, {"title": e.display()}, lines, status_code=422)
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
    if _to_quote(request, form):
        return _quote_result(request, db, auth, req, "를 요청했어요")
    return flash_redirect(f"/sales/requests/{req.id}", "request_submit")  # 바로 접수 대기


@router.post("/from-quote/{quote_id}/die")
async def create_die_from_quote(
    request: Request, quote_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """견적 → 목형 의뢰 (고른 견적 판). 바로 목형실 접수 대기."""
    require_perm(auth, perm.REQUEST_EDIT)
    form = await request.form()
    data = {k: v for k, v in form.items() if k != "plate" and isinstance(v, str)}
    try:
        values = parse_row(db, None, data, _header_fields(db, "die"), partial=False)
    except FieldErrors as e:
        raise BusinessError(" / ".join(e.errors.values())) from e
    q = db.get(Quote, quote_id)
    if q is None:
        raise NotFoundError("견적을 찾을 수 없어요.")
    req = svc.create_die_from_quote(db, q, _ids(form.getlist("plate")), values)
    if _to_quote(request, form):
        return _quote_result(request, db, auth, req, "를 요청했어요")
    return flash_redirect(f"/sales/requests/{req.id}", "request_submit")


@router.post("/from-plate/{layout_id}")
def create_from_plate(layout_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    """판 대장 → 목형 의뢰 (작성 상태로 만들고 의뢰 화면에서 정보를 채워 의뢰)."""
    require_perm(auth, perm.REQUEST_EDIT)
    lay = db.get(Layout, layout_id)
    if lay is None:
        raise NotFoundError("판을 찾을 수 없어요.")
    req = svc.create_die_from_layouts(db, lay.customer_id, [lay.id], {})
    return flash_redirect(f"/sales/requests/{req.id}", "created")


# ================================================================ 상세


def _steps(req: DesignRequest) -> list[tuple[str, str, Any]]:
    """의뢰 → 접수 → 작업 → 확정 띠: (상태, 이름, 시각)."""
    at = {
        "submitted": req.submitted_at,
        "accepted": req.accepted_at,
        "working": req.started_at,
        "confirmed": req.confirmed_at,
    }
    return [(s, rules.REQUEST_STATUS[s], at[s]) for s in rules.REQUEST_STEPS]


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
    fields = _header_fields(db, req.kind)
    die_kind = req.kind == "die"
    return render(
        templates,
        request,
        "sales/requests/detail.html",
        {
            "page_title": req.title or req.code,
            "req": req,
            "rules": rules,
            "kind_label": svc.kind_label(req),
            "receiver": svc.RECEIVER[req.kind],
            "list_path": LIST_PATH[req.kind],
            "steps": _steps(req),
            "header_fields": fields,
            "header_values": {f.name: getattr(req, f.name) for f in fields},
            "designer": db.get(AppUser, req.designer_id) if req.designer_id else None,
            # 고객 담당자 (12/28): 고객 정보의 담당에서 고르기 (직접 써도 된다)
            "options": {
                **field_options(db, [*fields, PRODUCT_FIELD]),
                "item_id": customer_products(db, req.customer_id),  # 고객의 제품만 (12/28)
                "contact_name": svc.contact_choices(db, req.customer_id),
            },
            "errors": errors or {},
            "error_item": error_item,
            "designs": svc.designs_of(db, req) if not die_kind else {},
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
            # 고객 파일 (12/25): 영업이 의뢰를 쓸 때(작성·보완 요청) 첨부
            "customer_files": dfiles.current(db, request_id=req.id) if not die_kind else [],
            "can_attach": not die_kind
            and req.status in rules.REQUEST_EDITABLE
            and auth.can(perm.REQUEST_EDIT),
            "max_mb": dfiles.max_bytes(db) // (1024 * 1024),
            "editable": req.status in rules.REQUEST_EDITABLE and auth.can(perm.REQUEST_EDIT),
            "can_edit": auth.can(perm.REQUEST_EDIT),
            "can_accept": auth.can(_accept_perm(req)),
            "designers": svc.designer_choices(db) if not die_kind else [],
            "done": {ri.id: svc.target_done(db, ri) for ri in req.items},
            "addable": svc.unlinked_quote_plates(db, req.quote)
            if die_kind and req.quote is not None and req.status in rules.REQUEST_ACTIVE
            else [],
            # 판·목형 (v1.4 3.5·3.8·3.11): 목형 의뢰는 그 판, 디자인 의뢰는 제품이 앉은 판 (보기만)
            "dies": die.summary_for_request(db, req),
            "dl": dielines,
            "dl_files": {
                ri.dieline_set_id: die_files.of_set(db, ri.dieline_set_id)
                for ri in req.items
                if ri.dieline_set_id
            },
            "die_file_kinds": die_files.KIND,
            "briefs": {ri.id: md.item_brief(db, ri.item) for ri in req.items if ri.item},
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
        values = parse_row(db, None, data, _header_fields(db, req.kind), partial=False)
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
    if _to_quote(request, form) and req.quote_id:
        return _quote_result(request, db, auth, req, "에 제품을 더했어요")
    return flash_redirect(f"/sales/requests/{req.id}", "item_added")


@router.post("/{request_id}/plates")
async def add_plates(
    request: Request, request_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """목형 의뢰에 판 더하기 (견적 의뢰는 그 견적의 판)."""
    require_perm(auth, perm.REQUEST_EDIT)
    req = _request(db, request_id)
    form = await request.form()
    svc.add_plates(db, req, _ids(form.getlist("plate")))
    if _to_quote(request, form) and req.quote_id:
        return _quote_result(request, db, auth, req, "에 판을 더했어요")
    return _back(req, "plate_added")


@router.post("/{request_id}/items/{ri_id}")
def update_item(
    request_id: int,
    ri_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """대상 줄: 목형 구분(신규·기존·수정, 목형실도 정한다)·예상 수량·메모."""
    req = _request(db, request_id)
    require_perm(auth, perm.REQUEST_EDIT, _accept_perm(req))
    ri = svc.get_request_item(req, ri_id)
    values = {k: (v.strip() or None) for k, v in data.items() if k in svc.ITEM_FIELDS}
    svc.update_request_item(db, req, ri, values)
    return _back(req, "saved")


@router.post("/{request_id}/items/{ri_id}/remove")
def remove_item(
    request_id: int, ri_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.REQUEST_EDIT)
    req = _request(db, request_id)
    svc.remove_item(db, req, svc.get_request_item(req, ri_id))
    return _back(req, "item_removed")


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
    back: str | None = Form(None),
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
        case "accept":  # 접수 = 담당 지정 (+ 디자인 의뢰는 제품마다 디자인 작업 시작)
            require_perm(auth, _accept_perm(req))
            svc.accept_and_start(db, req, designer_id)
            action = f"accept_{req.kind}"
        case "start-design":  # 접수한 디자인 의뢰: 제품마다 디자인 작업 열기
            require_perm(auth, perm.REQUEST_ACCEPT)
            svc.start_design_work(db, req, designer_id)
        case "start":  # 목형 의뢰: 판 구성·칼사이즈 작업 시작
            require_perm(auth, perm.DIE_REQUEST_ACCEPT)
            svc.start_work(db, req)
        case _:
            raise NotFoundError("없는 동작이에요.")
    # 디자인 작업 목록 「새 의뢰」에서 접수하면 그 목록으로 (12/25)
    target = back if back and back.startswith("/") and not back.startswith("//") else None
    return flash_redirect(target or f"/sales/requests/{req.id}", f"request_{action}")
