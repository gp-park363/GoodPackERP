"""판 구성 화면: 작성(품목·조) → 배부 비율·사용률 자동 계산 → 생산 확인 → 확정 (설계서 6장)."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, aliased

from app.core import audit, files
from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.core.files import FileObject
from app.domain.masterdata import dielines, rules, tools
from app.domain.masterdata import permissions as perm
from app.domain.masterdata import service as svc
from app.domain.masterdata.models import Asset, Customer, Item, Layout, LayoutLine, LayoutTool
from app.domain.production import rules as prod_rules
from app.domain.production import tooling
from app.domain.production.models import Job
from app.domain.sales import permissions as sales_perm
from app.domain.sales import request as req_svc
from app.domain.sales import rules as sales_rules
from app.domain.sales import sheet_change
from app.domain.sales.models import (
    DesignRequest,
    Quote,
    QuoteLine,
    SalesOrder,
    SalesOrderLine,
    SheetChange,
)
from app.web.erp import audit_view
from app.web.erp.masters.engine import Field, FieldErrors, display_value, label_value, parse_row
from app.web.erp.masters.specs import CUSTOMER, F_GROUP_NOTES, Ref, item_fields, item_groups
from app.web.erp.routers.items import _notes_ctx, note_rows
from app.web.erp.routers.masters import field_options, flash_redirect, form_dict, require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/masterdata/layouts")

SHEET = Ref(Item, where=lambda m: m.category.in_(("P", "S")))
HEADER_FIELDS = [
    Field("customer_id", "고객", "ref", required=True, ref=CUSTOMER),
    Field("name", "판 구성명", required=True),
    Field("sheet_item_id", "시트 자재(원지·원단)", "ref", ref=SHEET),
    Field("liner_item_id", "합지 원단", "ref", ref=SHEET, help="합지는 원지와 원단 둘 다"),
    Field("sheet_length", "시트 장(mm)", "int", required=True),
    Field("sheet_width", "시트 폭(mm)", "int", required=True),
    Field("liner_length", "합지 원단 장(mm)", "int", help="합지일 때만. 원지와 달라도 돼요"),
    Field("liner_width", "합지 원단 폭(mm)", "int"),
    Field("note", "비고", "textarea"),
]
# 기본 정보는 판 이름만 (12/28): 원지·원단과 규격은 판 사양 한 곳에서. 판 비고는 비고 탭에서 (12/26)
NAME_FIELDS = [Field("name", "판 이름", required=True)]
# 판 사양 카드가 없는 판(기준 판으로 쓰는 제품이 없음: 견적 지정 판·빈 판)은 기본 정보에서 시트를
SHEET_FIELDS = [f for f in HEADER_FIELDS[2:] if f.name != "note"]
# 목형실은 조·칼사이즈·시트 크기만 고친다 (12/15). 시트 자재는 영업(견적)이 정한다
LOCKED_FIELDS = ["sheet_item_id", "liner_item_id"]


def _basic_fields(has_plate_spec: bool) -> list[Field]:
    return NAME_FIELDS if has_plate_spec else NAME_FIELDS + SHEET_FIELDS


# 판 사양 (12/24 판 먼저 구조): 품목 양식의 판 칸을 판 화면에서 고친다 (같은 판 제품이 함께)
PLATE_FORM = (
    "paper_item_id",
    "paper_length",
    "paper_width",
    "board_item_id",
    "board_length",
    "board_width",
    "sabari",
    *rules.PRINT_FIELDS,
    "resin_plate_supply",
    "coating",
    "finishes",
)
# 목형실은 조·칼사이즈·시트 크기만 고친다 (12/15): 판 사양에서는 원지·원단 규격만 (12/28)
MOLD_PLATE_FIELDS = ("paper_length", "paper_width", "board_length", "board_width")


def plate_ctx(
    db: Session,
    lay: Layout,
    auth: AuthInfo,
    values: dict[str, Any] | None = None,
    errors: dict[str, str] | None = None,
) -> dict[str, Any]:
    """판 사양 칸: 이 판을 기준 판으로 쓰는 첫 제품의 양식으로 보이고 고친다 (값은 판에 있다)."""
    users = svc.plate_users(db, lay.id)
    if not users:
        return {"plate_rep": None, "plate_users": []}
    rep = users[0]
    all_fields = [f for f in item_fields(rep.category) if f.name in PLATE_FORM]
    item_ok = auth.can(perm.ITEM_PERM[rep.category])
    mold_ok = auth.can(perm.LAYOUT_EDIT) and lay.locked_at is None  # 규격만 (12/28)
    groups = item_groups(rep.category, all_fields)
    return {
        "plate_rep": rep,
        "plate_users": users,
        "plate_groups": groups,
        "plate_values": values
        or {f.name: display_value(db, f, getattr(rep, f.name)) for f in all_fields},
        "plate_errors": errors or {},
        "plate_options": field_options(db, all_fields),
        "plate_labels": {
            f.name: label_value(db, f, getattr(rep, f.name))
            for f in all_fields
            if f.kind in ("ref", "code", "choice", "multi")
        },
        "group_notes": F_GROUP_NOTES,
        # 생산에 쓰인 판은 새 버전에서 고친다 (12/25)
        "can_plate": lay.status != "stopped"
        and not svc.plate_in_production(db, lay.id)
        and (item_ok or mold_ok),
        "plate_locked_fields": []
        if item_ok
        else [f.name for f in all_fields if f.name not in MOLD_PLATE_FIELDS],
        "plate_steps": svc.plate_routing_lines(db, lay.id),
        "plate_used": svc.plate_routing_lock(db, lay.id),  # 판 공정 잠김 까닭 (12/26·12/28)
        "routing_label": svc.routing_label,
    }


def _layout(db: Session, layout_id: int) -> Layout:
    lay = db.get(Layout, layout_id)
    if lay is None:
        raise NotFoundError("판 구성을 찾을 수 없어요.")
    return lay


LIST_DIE = {"yes": "목형 있음", "no": "목형 없음"}


@router.get("")
def list_layouts(
    request: Request,
    db: DB,
    q: str | None = None,
    status: str | None = None,
    quote: str | None = None,
    die: str | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """판 대장 (기준정보, 12/24): 기본은 정식 코드 판. 견적 판(임시 코드)은 고를 때만."""
    require_perm(auth, perm.VIEW)
    sheet = aliased(Item)
    stmt = select(Layout).join(Customer).outerjoin(sheet, sheet.id == Layout.sheet_item_id)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                Layout.code.ilike(like),
                Layout.name.ilike(like),
                Customer.name.ilike(like),
                Customer.code.ilike(like),
                sheet.name.ilike(like),
                sheet.code.ilike(like),
            )
        )
    if status in rules.LAYOUT_STATUS:
        stmt = stmt.where(Layout.status == status)
    with_quote = quote == "on"
    if not with_quote:
        stmt = stmt.where(Layout.code_pending.is_(False))
    has_die = (
        select(LayoutTool.id)
        .where(LayoutTool.layout_id == Layout.id, LayoutTool.kind == "MD")
        .exists()
    )
    if die == "yes":
        stmt = stmt.where(has_die)
    elif die == "no":
        stmt = stmt.where(~has_die)
    layouts = db.scalars(stmt.order_by(Layout.code.desc()).limit(200)).unique().all()
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    ids = [lay.id for lay in layouts]
    dies: dict[int, Asset] = {}
    if ids:
        for lt, asset in db.execute(
            select(LayoutTool, Asset)
            .join(Asset, Asset.id == LayoutTool.asset_id)
            .where(LayoutTool.layout_id.in_(ids), LayoutTool.kind == "MD")
        ):
            dies[lt.layout_id] = asset
    sheet_ids = {i for lay in layouts for i in (lay.sheet_item_id, lay.liner_item_id) if i}
    sheets = (
        {it.id: it for it in db.scalars(select(Item).where(Item.id.in_(sheet_ids)))}
        if sheet_ids
        else {}
    )
    return render(
        templates,
        request,
        "layouts/list.html",
        {
            "page_title": "판 대장",
            "box_size": svc.box_size_text,
            "blank_size": svc.blank_size_text,
            "print_text": svc.print_text,
            "layouts": layouts,
            "dies": dies,
            "sheets": sheets,
            "q": q or "",
            "status": status or "",
            "with_quote": with_quote,
            "die": die or "",
            "die_choices": LIST_DIE,
            "total": total,
            "rules": rules,
            "can_edit": auth.can(perm.LAYOUT_EDIT),
            "can_import": auth.can(perm.ITEM_PERM["F"]),  # 판 시트 엑셀 (12/25)
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


def _new_page(
    request: Request,
    db: Session,
    customer: Customer | None,
    *,
    picked: dict[int, int] | None = None,
    form: dict[str, Any] | None = None,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    """품목 먼저 고르기 (12/14): 고객 → 같은 원지·원단 묶음에서 품목·조 → 구성품·시트."""
    cust_field = HEADER_FIELDS[0]
    return render(
        templates,
        request,
        "layouts/new.html",
        {
            "page_title": "판 구성 작성",
            "cust_field": cust_field,
            "cust_values": {"customer_id": customer.code if customer else ""},
            "options": field_options(db, [cust_field]),
            "customer": customer,
            "groups": svc.layout_candidates(db, customer.id) if customer else [],
            "picked": picked or {},
            "form": form or {"include_components": "on"},
            "error": error,
            "rules": rules,
        },
        status_code=status_code,
    )


def _customer_by_code(db: Session, code: Any) -> Customer | None:
    code = str(code or "").strip()
    if not code:
        return None
    return db.scalar(select(Customer).where(Customer.code == code, Customer.is_active.is_(True)))


@router.get("/new")
def new_layout(
    request: Request,
    db: DB,
    customer: str | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.LAYOUT_EDIT)
    cust = _customer_by_code(db, customer)
    error = "고객을 찾을 수 없어요. 코드를 확인해 주세요." if customer and cust is None else None
    return _new_page(request, db, cust, error=error)


def _int(v: Any) -> int | None:
    try:
        n = int(str(v).strip())
    except ValueError:
        return None
    return n


@router.post("/new")
async def create_layout(
    request: Request, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.LAYOUT_EDIT)
    form = await request.form()
    data = {k: str(v) for k, v in form.items()}
    cust = _customer_by_code(db, data.get("customer"))
    if cust is None:
        return _new_page(request, db, None, error="고객을 먼저 골라 주세요.", status_code=422)
    picked: dict[int, int] = {}
    for raw in form.getlist("item"):
        item_id = _int(raw)
        if item_id is not None:
            picked[item_id] = _int(data.get(f"up_{item_id}")) or 1
    try:
        with db.begin_nested():  # 실패하면 이 만들기만 되돌린다
            lay = svc.create_layout_from_items(
                db,
                cust.id,
                list(picked.items()),
                include_components=data.get("include_components") == "on",
                name=data.get("name", "").strip() or None,
                sheet_length=_int(data.get("sheet_length")),
                sheet_width=_int(data.get("sheet_width")),
                liner_length=_int(data.get("liner_length")),
                liner_width=_int(data.get("liner_width")),
                note=data.get("note", "").strip() or None,
            )
    except BusinessError as e:
        return _new_page(
            request, db, cust, picked=picked, form=data, error=e.display(), status_code=422
        )
    return flash_redirect(f"/masterdata/layouts/{lay.id}", "created")


TABS = (
    ("spec", "판 사양"),
    ("routing", "판 공정"),
    ("notes", "비고"),  # 12/26
    ("lines", "앉은 제품"),
    ("tools", "목형·판"),
    ("usage", "쓰인 곳"),
    ("history", "이력"),
    ("board", "게시판"),  # 12/25
)
TAB_KEYS = {k for k, _ in TABS}


@dataclass
class UsageRow:
    code: str
    href: str
    items: str
    status: str
    on: date | None


def _usage(db: Session, lay: Layout) -> list[tuple[str, list[UsageRow]]]:
    """이 판을 쓰는 견적·수주·Job (최근 순, 50건까지)."""
    quotes: dict[int, UsageRow] = {}
    for ln, q in db.execute(
        select(QuoteLine, Quote)
        .join(Quote, Quote.id == QuoteLine.quote_id)
        .where(QuoteLine.layout_id == lay.id)
        .order_by(Quote.id.desc(), QuoteLine.seq)
    ):
        row = quotes.setdefault(
            q.id,
            UsageRow(
                q.code,
                f"/sales/quotes/{q.id}",
                "",
                sales_rules.QUOTE_STATUS.get(q.status, q.status),
                q.quote_date,
            ),
        )
        row.items = ", ".join(x for x in (row.items, ln.item.name) if x)
    orders: dict[int, UsageRow] = {}
    for oln, o in db.execute(
        select(SalesOrderLine, SalesOrder)
        .join(SalesOrder, SalesOrder.id == SalesOrderLine.order_id)
        .where(SalesOrderLine.layout_id == lay.id)
        .order_by(SalesOrder.id.desc(), SalesOrderLine.seq)
    ):
        orow = orders.setdefault(
            o.id,
            UsageRow(
                o.code,
                f"/sales/orders/{o.id}",
                "",
                sales_rules.ORDER_STATUS.get(o.status, o.status),
                o.order_date,
            ),
        )
        orow.items = ", ".join(x for x in (orow.items, oln.item.name) if x)
    jobs = [
        UsageRow(
            j.code,
            f"/production/jobs/{j.id}",
            "",
            prod_rules.JOB_STATUS.get(j.status, j.status),
            j.created_at.date() if j.created_at else None,
        )
        for j in db.scalars(
            select(Job).where(Job.layout_id == lay.id).order_by(Job.id.desc()).limit(50)
        )
    ]
    return [
        ("견적", list(quotes.values())[:50]),
        ("수주", list(orders.values())[:50]),
        ("Job", jobs),
    ]


def _versions(db: Session, lay: Layout) -> list[Layout]:
    """같은 판의 버전들 (견적 판은 그 판만)."""
    if not lay.serial:
        return [lay]
    return list(
        db.scalars(
            select(Layout)
            .where(Layout.customer_id == lay.customer_id, Layout.serial == lay.serial)
            .order_by(Layout.layout_version.desc())
        )
    )


def _history(db: Session, lay: Layout) -> list[audit.AuditLog]:
    line_ids = [ln.id for ln in lay.lines]
    cond = (audit.AuditLog.entity == "layout") & (audit.AuditLog.entity_id == lay.id)
    if line_ids:
        cond = cond | (
            (audit.AuditLog.entity == "layout_line") & audit.AuditLog.entity_id.in_(line_ids)
        )
    return list(
        db.scalars(select(audit.AuditLog).where(cond).order_by(audit.AuditLog.id.desc()).limit(100))
    )


def _name_editable(db: Session, lay: Layout, auth: AuthInfo) -> bool:
    """기본 정보(판 이름·빈 판의 시트 규격)를 고칠 수 있나: 목형 발주 전, 생산 전, 판 권한."""
    return (
        lay.status in ("draft", "confirmed")
        and lay.locked_at is None
        and not svc.plate_in_production(db, lay.id)
        and auth.can(perm.LAYOUT_EDIT)
    )


def _detail(
    request: Request,
    db: Session,
    lay: Layout,
    auth: AuthInfo,
    tab: str = "spec",
    *,
    errors: dict[str, str] | None = None,
    status_code: int = 200,
    toast: str | None = None,
    plate_values: dict[str, Any] | None = None,
    plate_errors: dict[str, str] | None = None,
) -> Response:
    if tab not in TAB_KEYS:
        tab = "spec"
    used = svc.plate_in_production(db, lay.id)
    basic = _basic_fields(bool(svc.plate_users(db, lay.id)))
    extra: dict[str, Any] = {}
    if tab == "usage":
        extra["usage"] = _usage(db, lay)
    elif tab == "notes":
        _notes_ctx(db, extra, lay, _can_notes(db, lay, auth))
        extra["notes_url"] = f"/masterdata/layouts/{lay.id}/notes"
        extra["notes_hint"] = (
            "판 비고: 이 판의 모든 제품에 해당하는 비고예요. "
            "한 제품에만 해당하면 그 제품의 비고 탭에 적어요."
        )
    elif tab == "history":
        extra |= {
            "versions": _versions(db, lay),
            "logs": _history(db, lay),
            "action_label": audit_view.action_label,
            "log_changes": audit_view.changes,
        }
    return render(
        templates,
        request,
        "layouts/detail.html",
        {
            **plate_ctx(db, lay, auth, plate_values, plate_errors),
            **extra,
            "tab": tab,
            "tabs": TABS,
            "page_title": lay.name,
            "lay": lay,
            "rules": rules,
            "warnings": svc.layout_warnings(db, lay),
            # 박스 면적·박스 사용률 (12/28): 칼사이즈 사용률과 함께 보인다
            "box": svc.layout_box_area(lay),
            "fields": basic,
            "values": {f.name: display_value(db, f, getattr(lay, f.name)) for f in basic},
            "locked_fields": LOCKED_FIELDS,
            "pending_changes": svc.layout_changes(lay) if lay.status == "draft" else [],
            "can_ack": auth.can(sales_perm.QUOTE_EDIT) or auth.can(sales_perm.REQUEST_EDIT),
            "errors": errors or {},
            "options": field_options(db, basic),
            "editable": _name_editable(db, lay, auth),
            # 생산에 쓰인 판 (12/26): 비고만 고치고, 목형·판은 빈 칸 연결·판배열 파일 첫 등록만
            "plate_used": used,
            "can_edit": auth.can(perm.LAYOUT_EDIT),
            "layout_file": db.get(FileObject, lay.file_id) if lay.file_id else None,
            "sheet": db.get(Item, lay.sheet_item_id) if lay.sheet_item_id else None,
            "liner": db.get(Item, lay.liner_item_id) if lay.liner_item_id else None,
            "request_": db.get(DesignRequest, lay.request_id) if lay.request_id else None,
            # 목형 의뢰 (12/24 분리): 진행 중이면 그 의뢰, 없으면 영업이 여기서 의뢰한다
            "die_request": req_svc.active_die_request_of(db, lay.id),
            # 칼선 (12/29): 구성·조·칼사이즈·시트 크기·판배열·목형은 칼선에서 온다
            "dl": dielines.brief(db, lay.dieline),
            "sales_rules": sales_rules,
            "can_die_request": auth.can(sales_perm.REQUEST_EDIT) and lay.status != "stopped",
            "box_size": svc.box_size_text,
            "blank_size": svc.blank_size_text,
            # 발주 변경 (변경 검토 3.6)
            "purchases": sheet_change.purchases(db, lay),
            "change": sheet_change.open_change(db, lay),
            "changes": db.scalars(
                select(SheetChange)
                .where(SheetChange.layout_id == lay.id)
                .order_by(SheetChange.id.desc())
            ).all(),
            "change_orders": sheet_change.orders_on(db, lay),
            "cost_kinds": sheet_change.COST_KIND,
            "can_resolve": auth.can(sales_perm.ORDER_EDIT),
            # 목형·판 (12/17): 칸마다 하나, 같은 고객 것을 여러 판 구성이 함께 쓴다
            "slots": tools.slots(db, lay),
            "tool_candidates": {k: tools.candidates(db, lay, k) for k in tools.KIND_LABEL},
            "can_tool": {k: _can_tool(auth, k) for k in tools.KIND_LABEL},
        },
        status_code=status_code,
        block="tab" if request.headers.get("HX-Target") == "tab" else "content",
        toast=toast,
    )


@router.get("/{layout_id}")
def layout_detail(
    request: Request,
    layout_id: int,
    db: DB,
    tab: str = "spec",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.VIEW)
    return _detail(request, db, _layout(db, layout_id), auth, tab)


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
        basic = _basic_fields(bool(svc.plate_users(db, lay.id)))
        edit = [f for f in basic if f.name not in LOCKED_FIELDS]
        values = parse_row(db, None, data, edit, partial=False)
    except FieldErrors as e:
        return _detail(request, db, lay, auth, "spec", errors=e.errors, status_code=422)
    svc.update_layout(db, lay, values)
    return _detail(request, db, lay, auth, "spec", toast="저장했어요")


def _line(lay: Layout, line_id: int) -> LayoutLine:
    line = next((ln for ln in lay.lines if ln.id == line_id), None)
    if line is None:
        raise NotFoundError("판 구성 줄을 찾을 수 없어요.")
    return line


def _can_notes(db: Session, lay: Layout, auth: AuthInfo) -> bool:
    """판 비고는 판을 고치는 쪽(목형실)과 판을 쓰는 제품을 고치는 쪽(영업)이 적는다 (12/26)."""
    if lay.status == "stopped":
        return False
    users = svc.plate_users(db, lay.id)
    return auth.can(perm.LAYOUT_EDIT) or any(auth.can(perm.ITEM_PERM[u.category]) for u in users)


@router.post("/{layout_id}/notes")
async def save_notes(
    request: Request, layout_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """비고 탭 저장 (12/26): 기본 비고 + 공정 비고. 생산에 쓰인 판도 고칠 수 있다."""
    lay = _layout(db, layout_id)
    if not _can_notes(db, lay, auth):
        require_perm(auth, perm.LAYOUT_EDIT)
    form = await request.form()
    svc.save_notes(db, lay, str(form.get("note") or ""), note_rows(form))
    return _detail(request, db, lay, auth, "notes", toast="비고를 저장했어요")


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
    return _detail(request, db, lay, auth, "lines")


@router.post("/{layout_id}/blank")
def update_blank(
    request: Request,
    layout_id: int,
    db: DB,
    blank_length: str = Form(""),
    blank_width: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """목형실: 판의 칼사이즈 고치기 (12/24 칼사이즈는 목형과 1:1, 판에 하나)."""
    require_perm(auth, perm.LAYOUT_EDIT)
    lay = _layout(db, layout_id)
    svc.update_layout_blank(db, lay, blank_length, blank_width)
    return _detail(request, db, lay, auth, "spec", toast="칼사이즈를 고쳤어요")


@router.post("/{layout_id}/spec")
def update_plate_spec(
    request: Request,
    layout_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """판 사양 고치기 (12/24): 이 판을 쓰는 제품이 함께 바뀌고 사양 차수가 오른다."""
    lay = _layout(db, layout_id)
    ctx = plate_ctx(db, lay, auth)
    rep: Item | None = ctx["plate_rep"]
    if rep is None:
        raise BusinessError("이 판을 기준 판으로 쓰는 제품이 없어요.")
    if not ctx["can_plate"] and not _name_editable(db, lay, auth):
        require_perm(auth, perm.ITEM_PERM[rep.category])
    mold_only = not auth.can(perm.ITEM_PERM[rep.category])
    if lay.status == "stopped":
        raise BusinessError("중지된 판은 고칠 수 없어요.")
    if svc.plate_in_production(db, lay.id):
        raise BusinessError(
            f"생산에 쓰인 판이라 고칠 수 없어요: {lay.code}", "새 버전을 만들어 고쳐 주세요."
        )
    name = str(data.get("name") or "").strip()
    if name and name != lay.name and _name_editable(db, lay, auth):  # [저장] 한 번 (12/28)
        svc.update_layout(db, lay, {"name": name})
    fields = [f for _, fs in ctx["plate_groups"] for f in fs]
    if not ctx["can_plate"]:
        fields = []
    if mold_only:  # 목형실: 원지·원단 규격만, 처음 값은 남겨 영업이 확인 (12/15·12/28)
        mats = ("paper_item_id", "board_item_id")  # 규격은 자재와 같이 읽는다: 지금 자재 그대로
        fields = [f for f in fields if f.name in MOLD_PLATE_FIELDS or f.name in mats]
        data = data | {k: ctx["plate_values"].get(k, "") for k in mats}
        svc.keep_layout_origin(lay)
    try:
        if fields:
            values = parse_row(db, None, data, fields, partial=False)
            svc.update_item(
                db, rep, values, allow_duplicate=True, reason=data.get("spec_reason") or None
            )
            if mold_only:
                svc.after_mold_edit(db, lay)
    except FieldErrors as e:
        return _detail(
            request,
            db,
            lay,
            auth,
            "spec",
            plate_values=data,
            plate_errors=e.errors,
            status_code=422,
        )
    return flash_redirect(f"/masterdata/layouts/{layout_id}", "saved")


@router.post("/{layout_id}/sheet-change")
def propose_change(
    layout_id: int, db: DB, proposal: str = Form(""), auth: AuthInfo = Depends(current_auth)
) -> Response:
    """목형실: 발주 규격에 앉힐 수 없어 변경안 등록 (변경 검토 3.6)."""
    require_perm(auth, perm.LAYOUT_EDIT)
    sheet_change.propose(db, _layout(db, layout_id), proposal)
    return flash_redirect(f"/masterdata/layouts/{layout_id}?tab=usage", "sheet_change")


@router.post("/{layout_id}/sheet-change/{change_id}/resolve")
def resolve_change(
    layout_id: int,
    change_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """담당 영업: 처리 완료와 비용 선택 (고객 청구·영업비·손실, 건마다)."""
    require_perm(auth, sales_perm.ORDER_EDIT)
    ch = db.get(SheetChange, change_id)
    if ch is None or ch.layout_id != layout_id:
        raise NotFoundError("발주 변경을 찾을 수 없어요.")
    costs = []
    for i in range(3):
        amount = str(data.get(f"amount_{i}") or "").replace(",", "").strip()
        if not amount:
            continue
        try:
            value = Decimal(amount)
            order_id = int(str(data.get(f"order_{i}") or ""))
        except (InvalidOperation, ValueError) as e:
            raise BusinessError("비용 금액과 수주를 확인해 주세요.") from e
        costs.append(
            sheet_change.CostInput(order_id, str(data.get(f"kind_{i}") or ""), value,
                                   str(data.get(f"note_{i}") or ""))
        )  # fmt: skip
    sheet_change.resolve(db, ch, str(data.get("resolution") or ""), costs)
    return flash_redirect(f"/masterdata/layouts/{layout_id}?tab=usage", "sheet_change_done")


@router.post("/{layout_id}/file")
def layout_file(
    layout_id: int,
    db: DB,
    file: UploadFile | None = File(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """판배열 파일 등록 (목형실, 12/17). 생산·외주처 포털은 받아 쓰기만.
    목형 파일(12/25)에 쌓인다: 새로 올리면 앞 파일은 지난 파일."""
    from app.domain.sales import die_files

    require_perm(auth, perm.LAYOUT_EDIT)
    lay = _layout(db, layout_id)
    if lay.file_id and svc.plate_in_production(db, lay.id):
        raise BusinessError(PLATE_USED, "새 버전을 만들어 바꿔 주세요.")
    if file is None or not file.filename:
        raise BusinessError("파일을 골라 주세요.")
    obj = die_files.store(db, file.file, file.filename, file.content_type)
    die_files.add(db, lay, "layout", obj)
    return flash_redirect(f"/masterdata/layouts/{layout_id}?tab=tools", "saved")


@router.get("/{layout_id}/file")
def layout_file_download(
    layout_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.VIEW)
    lay = _layout(db, layout_id)
    if lay.file_id is None:
        raise NotFoundError("판배열 파일이 없어요.")
    obj, fh = files.open_for_download(db, lay.file_id, purpose=f"판배열 {lay.code}")
    return StreamingResponse(
        fh,
        media_type=obj.content_type or "application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(obj.original_name)}"},
    )


PLATE_USED = "생산에 쓰인 판이라 연결된 목형·판과 판배열 파일은 바꿀 수 없어요."


def _can_tool(auth: AuthInfo, kind: str) -> bool:
    """목형 칸 = 목형실(판 구성·목형 대장), 박·수지판 칸 = 영업·추가 역할."""
    if kind == "MD":
        return auth.can_any(perm.LAYOUT_EDIT, perm.ASSET_EDIT)
    return auth.can(perm.ASSET_PLATE)


@router.post("/{layout_id}/tools")
def link_tool(
    layout_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """판배열 칸에 기존 목형·판 연결 (12/17). 칸이 다 차면 발주 전 준비 작업은 생략된다."""
    lay = _layout(db, layout_id)
    asset = db.scalar(select(Asset).where(Asset.code == str(data.get("asset") or "").strip()))
    if asset is None:
        raise BusinessError("연결할 목형·판을 골라 주세요.")
    if not _can_tool(auth, asset.kind):
        require_perm(auth, perm.ASSET_PLATE if asset.kind != "MD" else perm.LAYOUT_EDIT)
    detail = str(data.get("detail") or "").strip()
    detail_id = int(detail) if detail.isdigit() else None
    if svc.plate_in_production(db, lay.id) and tools.tool(db, lay.id, asset.kind, detail_id):
        raise BusinessError(PLATE_USED, "새 버전을 만들어 바꿔 주세요.")
    tools.link(db, lay, asset, detail_id)
    closed = tooling.close_filled(db, lay)
    msg = "tool_linked_skip" if closed else "tool_linked"
    return flash_redirect(f"/masterdata/layouts/{layout_id}?tab=tools", msg)


@router.post("/{layout_id}/tools/{link_id}/remove")
def unlink_tool(
    layout_id: int, link_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    lt = db.get(LayoutTool, link_id)
    if lt is None or lt.layout_id != layout_id:
        raise NotFoundError("연결을 찾을 수 없어요.")
    if not _can_tool(auth, lt.kind):
        require_perm(auth, perm.ASSET_PLATE if lt.kind != "MD" else perm.LAYOUT_EDIT)
    if svc.plate_in_production(db, layout_id):
        raise BusinessError(PLATE_USED, "새 버전을 만들어 바꿔 주세요.")
    tools.unlink(db, lt)
    return flash_redirect(f"/masterdata/layouts/{layout_id}?tab=tools", "tool_unlinked")


@router.post("/{layout_id}/{action}")
def transition(
    layout_id: int,
    action: str,
    db: DB,
    next: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    lay = _layout(db, layout_id)
    match action:
        case "confirm":
            require_perm(auth, perm.LAYOUT_EDIT)
            svc.confirm_layout(db, lay)
            if next.startswith("/") and not next.startswith("//"):  # 목형 의뢰 화면으로 (12/24)
                return flash_redirect(next, "confirm")
        case "stop":
            require_perm(auth, perm.LAYOUT_EDIT)
            svc.stop_layout(db, lay)
        case "ack-changes":  # 영업: 목형실 수정 확인 (12/15)
            if not (auth.can(sales_perm.QUOTE_EDIT) or auth.can(sales_perm.REQUEST_EDIT)):
                require_perm(auth, sales_perm.QUOTE_EDIT)
            svc.ack_layout_changes(db, lay)
            if next.startswith("/") and not next.startswith("//"):  # 견적·의뢰 화면으로 돌아가기
                return flash_redirect(next, "ack-changes")
        case "new-version":
            require_perm(auth, perm.LAYOUT_EDIT)
            new = svc.new_layout_version(db, lay)
            return flash_redirect(f"/masterdata/layouts/{new.id}", "created")
        case _:
            raise NotFoundError("없는 동작이에요.")
    return flash_redirect(f"/masterdata/layouts/{layout_id}", action)
