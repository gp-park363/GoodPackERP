"""디자인부 업무 화면 (12/14): 디자인실(인쇄 사양)·목형실(칼사이즈·목형 발주)·출력실(출력 데이터).

품목의 인쇄 사양·칼사이즈 확정과 목형 발주·입고는 기준정보가 아니라 여기서 한다.
"""

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import setting
from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import permissions as md_perm
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import service as md
from app.domain.masterdata import tools
from app.domain.masterdata.models import Item, Layout, Partner
from app.domain.production import die, tooling
from app.domain.production import permissions as prod_perm
from app.domain.production import rules as prod_rules
from app.domain.production.models import Job, PrepTask
from app.domain.sales import design_dept as dept
from app.domain.sales import design_files as dfiles
from app.domain.sales import die_files
from app.domain.sales import permissions as perm
from app.domain.sales import request as req_svc
from app.domain.sales import rules as sales_rules
from app.domain.sales import service as sales_svc
from app.domain.sales.models import Design, DesignRequest, DesignRequestItem
from app.web.erp import nav, stats
from app.web.erp.masters.engine import Field, FieldErrors, Ref, display_value, parse_row
from app.web.erp.masters.specs import item_fields
from app.web.erp.routers.masters import field_options, flash_redirect, require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB, form_dict
from app.web.shared.templating import render

router = APIRouter(prefix="/design")


def _product(db: DB, item_id: int) -> Item:
    item = db.get(Item, item_id)
    if item is None or item.category not in md_rules.SPEC_CATEGORIES:
        raise NotFoundError("완제품·구성품을 찾을 수 없어요.")
    return item


# ================================================================ 디자인 전체 (기준정보 전체처럼)


@router.get("")
def index(request: Request, auth: AuthInfo = Depends(current_auth)) -> Response:
    """디자인 메뉴 한눈에: 디자인(디자인실)·목형(목형실)·출력(출력실) 업무 (12/14)."""
    require_perm(auth, perm.DESIGN_VIEW)
    item = next(g for s in nav.NAV for g in s.groups if g.label == "디자인")
    parts: dict[str, list[nav.NavItem]] = {}
    for i in item.items:
        if i.part and not i.hidden and nav.allowed(auth, i.perm):
            parts.setdefault(i.part, []).append(i)
    return render(
        templates,
        request,
        "design/index.html",
        {"page_title": "디자인", "parts": parts, "notes": INDEX_NOTES},
    )


INDEX_NOTES = {
    "디자인": "디자인실 업무",
    "목형": "목형실 업무",
    "출력": "출력실 업무",
    "/sales/requests": "디자인 의뢰 접수 → 작업 → 확정, 디자인 검토 회신",
    "/sales/designs": "새 의뢰 접수 → 시안·컨펌 → 인쇄 사양까지 확정, 제품마다 한 줄",
    "/design/register": "확정된 디자인과 파일·쓰인 수주",
    "/design/files": "고객 파일·디자인 파일·후가공 금형 파일을 한곳에서",
    "/design/print": "인쇄 방식·도수 요청값 → 확정값",
    "/sales/tooling": "박·형압판·수지판 발주·입고 (영업 업무, 추가 역할)",
    "/masterdata/layouts": "같은 고객·유형·원지·원단·공정끼리 판 구성, 사용률",
    "/design/dies": "새 의뢰 접수 → 칼사이즈 → 기존 목형 연결·신규 발주 = 확정, 판마다 한 줄",
    "/design/die-files": "고객 도면·판배열 파일·칼선 도면을 판마다",
    "/masterdata/assets": "목형 ID·관리번호·보관 위치, 판·파일·쓰인 Job",
    "/masterdata/plate-assets": "박·형압판·수지판 ID·관리번호·보관 위치 (영업 관리, 디자인 조회)",
    "/production/plates": "출력(소부) 작업: 인쇄 계획 순서대로 판 필요 시각순",
    "/design/proofs": "디자인 버전마다 교정지 번호·별색 데이터",
    "/design/cip": "판 × 디자인 버전마다 CIP 데이터",
}


# ================================================================ 디자인실: 인쇄 사양


@router.get("/print")
def print_list(
    request: Request, db: DB, view: str = "open", auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.DESIGN_VIEW)
    rows = dept.print_queue(db, show_all=view == "all")
    return render(
        templates,
        request,
        "design/print_list.html",
        {"page_title": "인쇄 사양 확정", "rows": rows, "view": view, "rules": md_rules},
    )


@router.get("/print/{item_id}")
def print_detail(
    request: Request, item_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.DESIGN_VIEW)
    item = _product(db, item_id)
    # 코팅·후가공도 디자인실이 고쳐서 확정한다 (담당 잠금, 12/18)
    finish = [f for f in item_fields(item.category) if f.name in ("coating", "finishes")]
    return render(
        templates,
        request,
        "design/print_detail.html",
        {
            "page_title": f"{item.name} 인쇄 사양",
            "item": item,
            "rules": md_rules,
            "print_labels": {f: md_rules.FIELD_LABELS.get(f, f) for f in md_rules.PRINT_FIELDS},
            "can_confirm": auth.can(md_perm.PRINT_CONFIRM),
            "can_unconfirm": can_unconfirm(auth, item, "print"),
            "finish_fields": finish,
            "finish_values": {f.name: display_value(db, f, getattr(item, f.name)) for f in finish},
            "finish_options": field_options(db, finish),
            "plate_users": md.plate_users(db, item.base_layout_id),
        },
    )


@router.post("/print/{item_id}")
def print_confirm(
    item_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """디자인실 인쇄 사양 확정 (v1.4 3.2)."""
    require_perm(auth, md_perm.PRINT_CONFIRM)
    values: dict[str, Any] = {}
    for f in md_rules.PRINT_FIELDS:
        raw = str(data.get(f) or "").strip()
        if f == "print_method":
            values[f] = raw or None
        elif raw:
            if not raw.isdigit():
                raise BusinessError("도수는 0 이상의 숫자로 넣어 주세요.")
            values[f] = int(raw)
        else:
            values[f] = None
    for f in ("coating", "finishes"):  # 여러 개 선택 칸: 고른 순서대로 쉼표
        if f in data:
            values[f] = str(data.get(f) or "").strip() or None
    md.confirm_print(db, _product(db, item_id), values, data.get("reason"))
    return flash_redirect(_back(data.get("back"), f"/design/print/{item_id}"), "print_confirmed")


def _back(back: Any, default: str) -> str:
    """디자인 작업 화면에서 고쳤으면 그 화면으로 (12/25). 다른 사이트 주소는 받지 않는다."""
    text = str(back or "")
    return text if text.startswith("/") and not text.startswith("//") else default


def can_unconfirm(auth: AuthInfo, item: Item, group: str) -> bool:
    """확정 해제 (12/18): 디자인리더는 전부, 디자인·목형은 자기가 확정한 것만."""
    if auth.can(md_perm.DESIGN_UNCONFIRM):
        return True
    perm_code, by = (
        (md_perm.PRINT_CONFIRM, item.print_confirmed_by)
        if group == "print"
        else (md_perm.BLANK_CONFIRM, item.blank_confirmed_by)
    )
    return auth.can(perm_code) and by == auth.user_id


@router.post("/print/{item_id}/unconfirm")
def print_unconfirm(
    item_id: int,
    db: DB,
    reason: str = Form(""),
    back: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """인쇄 사양 확정 해제 (사유): 다시 영업이 고칠 수 있다 (12/18)."""
    item = _product(db, item_id)
    if not can_unconfirm(auth, item, "print"):
        require_perm(auth, md_perm.DESIGN_UNCONFIRM)  # 권한 없음 응답
    md.unconfirm(db, item, "print", reason)
    return flash_redirect(_back(back, f"/design/print/{item_id}"), "unconfirmed")


# ================================================================ 목형실: 칼사이즈


def parse_blank(data: dict[str, Any]) -> dict[str, Any]:
    """칼사이즈 확정 값: 칼사이즈·박스 규격(12/18)·원지·원단 규격(12/20). 빈 칸은 그대로 둔다."""
    values: dict[str, Any] = {}
    for f in md_rules.BLANK_FIELDS:
        raw = str(data.get(f) or "").strip()
        values[f] = md.mm(raw, md_rules.FIELD_LABELS[f]) if raw else None
    for f in ("length", "width", "height"):
        raw = str(data.get(f) or "").strip()
        if raw:
            values[f] = md.mm(raw, md_rules.FIELD_LABELS.get(f, f))
    for f in md.SHEET_SIZE_FIELDS:
        raw = str(data.get(f) or "").replace(",", "").strip()
        if raw:
            if not raw.isdigit():
                raise BusinessError(f"{md_rules.FIELD_LABELS[f]}은(는) mm 정수로 넣어 주세요.")
            values[f] = int(raw)
    return values


@router.get("/blanks")
def blank_list(auth: AuthInfo = Depends(current_auth)) -> Response:
    """칼사이즈 확정은 목형 의뢰 작업 화면 안으로 옮겼다 (12/24). 예전 주소는 목형 의뢰로."""
    require_perm(auth, perm.DESIGN_VIEW)
    return RedirectResponse("/sales/requests/die", status_code=303)


@router.get("/blanks/{item_id}")
def blank_detail(
    request: Request, item_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.DESIGN_VIEW)
    item = _product(db, item_id)
    return render(
        templates,
        request,
        "design/blank_detail.html",
        {
            "page_title": f"{item.name} 칼사이즈",
            "item": item,
            "layout_dies": dept.item_layout_dies(db, item),
            "blank_labels": {f: md_rules.FIELD_LABELS.get(f, f) for f in md_rules.BLANK_FIELDS},
            "can_confirm": auth.can(md_perm.BLANK_CONFIRM),
            "can_unconfirm": can_unconfirm(auth, item, "blank"),
            "plate_users": md.plate_users(db, item.base_layout_id),
        },
    )


@router.post("/blanks/{item_id}")
def blank_confirm(
    item_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """목형실 칼사이즈 확정 (12/14)."""
    require_perm(auth, md_perm.BLANK_CONFIRM)
    md.confirm_blank(db, _product(db, item_id), parse_blank(data), data.get("reason"))
    return flash_redirect(f"/design/blanks/{item_id}", "blank_confirmed")


@router.post("/blanks/{item_id}/unconfirm")
def blank_unconfirm(
    item_id: int, db: DB, reason: str = Form(""), auth: AuthInfo = Depends(current_auth)
) -> Response:
    """칼사이즈 확정 해제 (사유): 구조·규격·원지·원단을 영업이 다시 고칠 수 있다 (12/18)."""
    item = _product(db, item_id)
    if not can_unconfirm(auth, item, "blank"):
        require_perm(auth, md_perm.DESIGN_UNCONFIRM)  # 권한 없음 응답
    md.unconfirm(db, item, "blank", reason)
    return flash_redirect(f"/design/blanks/{item_id}", "unconfirmed")


# ================================================================ 목형실: 목형 발주·입고


def _die_partners(db: DB) -> list[Partner]:
    return list(
        db.scalars(
            select(Partner)
            .where(Partner.kind.in_(("outsource", "both")), Partner.is_active.is_(True))
            .order_by(Partner.code)
        )
    )


@router.get("/dies")
def die_list(
    request: Request,
    db: DB,
    q: str | None = None,
    tab: str | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """목형 작업 (12/25 목형 메뉴 정리): 판마다 한 줄. 의뢰 받기 → 접수 → 판 구성·칼사이즈 →
    기존 목형 연결 또는 신규·수정 발주(= 확정) → 입고·연결 → 목형 대장. 의뢰 없이 생산 확정된
    Job의 목형도 여기서 발주한다. 목형비 처리 결정(영업리더·경리리더)도 이 화면 「목형비 결정」."""
    require_perm(auth, perm.DESIGN_VIEW, prod_perm.COST_DECIDE)
    cost_tasks = die.pending_cost_decisions(db)
    all_rows = dept.die_rows(db, q)
    if tab not in (*dept.DIE_TABS, "cost"):  # 처음 열면 할 일부터 (12/28): 새 의뢰가 있으면 새 의뢰
        if cost_tasks and not auth.can(perm.DESIGN_VIEW):
            tab = "cost"
        else:
            tab = "new" if dept.die_tab_rows(all_rows, "new") else "working"
    rows = dept.die_tab_rows(all_rows, tab) if tab != "cost" else []
    partners = _die_partners(db) if any(r.request is None for r in rows) else []
    jobs_open = [r for r in rows if r.request is None and r.task and r.task.status == "open"]
    prices = {
        r.task.id: tooling.price_table(db, "die", partners, r.layout)
        for r in jobs_open
        if r.task is not None
    }
    return render(
        templates,
        request,
        "design/dies.html",
        {
            "page_title": "목형 작업",
            "rows": rows,
            "tab": tab,
            "tabs": dept.DIE_TABS,
            "q": q or "",
            "die_partners": partners,
            "prices": prices,
            "cutlines": {
                r.task.id: die_files.cutline_choices(db, r.layout.id)
                for r in jobs_open
                if r.task is not None
            },
            "partner_names": {p.id: p.name for p in db.scalars(select(Partner))},
            "can_order": auth.can(prod_perm.DIE_ORDER),
            "can_accept": auth.can(perm.DIE_REQUEST_ACCEPT),
            "die_need": sales_rules.DIE_NEED,
            "cost_tasks": cost_tasks if tab == "cost" else [],
            "cost_count": len(cost_tasks),
            "cost_ctx": _cost_ctx(db, cost_tasks) if tab == "cost" else {},
            "can_decide": auth.can(prod_perm.COST_DECIDE),
            "cost_options": prod_rules.COST_OPTION,
            "default_cost_option": setting.get(db, setting.DIE_COST_OPTION),
            "list_states": stats.list_filters(db, "/design/dies", {"tab": tab}, auth.can),
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


def _plate(db: DB, ri_id: int) -> tuple[DesignRequest, DesignRequestItem, Layout]:
    ri = db.get(DesignRequestItem, ri_id)
    req = db.get(DesignRequest, ri.request_id) if ri else None
    if ri is None or req is None or req.kind != "die" or ri.layout is None:
        raise NotFoundError("목형 의뢰의 판을 찾을 수 없어요.")
    return req, ri, ri.layout


@router.get("/dies/plates/{ri_id}")
def plate_detail(
    request: Request, ri_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """목형 작업 (판 하나): 판 구성·칼사이즈를 보고 고친 뒤, 기존 목형 연결 또는 신규·수정 발주로
    확정한다. 판의 목형 파일도 여기서 올린다."""
    require_perm(auth, perm.DESIGN_VIEW)
    req, ri, lay = _plate(db, ri_id)
    row = next(
        (r for r in dept.die_rows(db, lay.code) if r.ri is not None and r.ri.id == ri.id),
        dept.DieRow(lay, req, ri, die.active_die(db, lay.id), tools.tool(db, lay.id, "MD")),
    )
    working = req.status in ("accepted", "working", "confirmed")
    can_confirm = (
        working and row.task is None and row.stage == "working" and lay.status != "stopped"
    )
    partners = _die_partners(db) if can_confirm else []
    item = req_svc.plate_item(lay)
    return render(
        templates,
        request,
        "design/die_plate.html",
        {
            "page_title": f"{lay.name} 목형 작업",
            "req": req,
            "ri": ri,
            "lay": lay,
            "row": row,
            "item": item,
            "blank_only": item is None or item.base_layout_id != lay.id,
            "blank_labels": {f: md_rules.FIELD_LABELS.get(f, f) for f in md_rules.BLANK_FIELDS},
            "can_blank": auth.can(md_perm.BLANK_CONFIRM)
            and working
            and not lay.locked_at
            and item is not None,
            "can_confirm": can_confirm and auth.can(prod_perm.DIE_ORDER),
            "can_accept": req.status == "submitted" and auth.can(perm.DIE_REQUEST_ACCEPT),
            "die_partners": partners,
            "prices": tooling.price_table(db, "die", partners, lay) if partners else {},
            "candidates": tools.candidates(db, lay, "MD") if can_confirm else [],
            "cutlines": die_files.cutline_choices(db, lay.id),
            "files": die_files.current(db, lay.id),
            "file_kinds": die_files.KIND,
            "can_files": auth.can(md_perm.LAYOUT_EDIT),
            "max_mb": dfiles.max_bytes(db) // (1024 * 1024),
            "die_need": sales_rules.DIE_NEED,
            "partner_names": {p.id: p.name for p in db.scalars(select(Partner))},
            "prep_status": prod_rules.PREP_STATUS,
            "cost_options": prod_rules.COST_OPTION,
            "box_size": md.box_size_text,
            "blank_size": md.blank_size_text,
            "md_rules": md_rules,
            "back": f"/design/dies/plates/{ri.id}",
        },
    )


@router.post("/dies/plates/{ri_id}/order")
def plate_order(
    ri_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """신규·수정 목형 발주 = 판 구성·칼사이즈 확정 (12/25). 발주하면 판이 잠긴다."""
    require_perm(auth, prod_perm.DIE_ORDER)
    req, ri, lay = _plate(db, ri_id)
    v = _order_values(db, data, cost_required=False)
    die.confirm_by_order(
        db,
        req,
        lay.id,
        partner_id=v["partner_id"],
        cost=v.get("cost"),
        due_date=v.get("due_date"),
        note=v.get("note"),
        design_file_id=_int(data.get("design_file_id")),
        need=str(data.get("need") or "new"),
    )
    return flash_redirect(f"/design/dies/plates/{ri.id}", "die_ordered")


@router.post("/dies/plates/{ri_id}/link")
def plate_link(
    ri_id: int,
    db: DB,
    asset_id: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """기존 목형 연결 = 판 구성·칼사이즈 확정 (12/25). 발주는 없다."""
    require_perm(auth, prod_perm.DIE_ORDER)
    req, ri, lay = _plate(db, ri_id)
    die.confirm_by_link(db, req, lay.id, int(asset_id) if asset_id.isdigit() else None)
    return flash_redirect(f"/design/dies/plates/{ri.id}", "die_linked")


def _int(raw: Any) -> int | None:
    text = str(raw or "").strip()
    return int(text) if text.isdigit() else None


def _order_values(db: DB, data: dict[str, Any], *, cost_required: bool) -> dict[str, Any]:
    fields = [
        Field("partner_id", "목형 업체", "ref", required=True, ref=Ref(Partner)),
        Field("cost", "목형비", "decimal", required=cost_required),
        Field("due_date", "입고 예정일", "date"),
        Field("note", "메모"),
    ]
    try:
        return parse_row(db, None, data, fields, partial=False)
    except FieldErrors as e:
        raise BusinessError(" / ".join(e.errors.values())) from e


def _cost_ctx(db: Session, tasks: list[PrepTask]) -> dict[int, dict[str, Any]]:
    """결정 대기 목형마다: 왜 결정하는지(의뢰 중지·수주 취소)와 연결된 의뢰·Job·수주."""
    out: dict[int, dict[str, Any]] = {}
    for t in tasks:
        job = db.get(Job, t.job_id) if t.job_id else None
        req = db.get(DesignRequest, t.request_id) if t.request_id else None
        out[t.id] = {
            "job": job,
            "order": job.order if job else None,
            "req": req,
            "layout": db.get(Layout, t.layout_id) if t.layout_id else None,
            "why": "수주 취소" if job is not None and job.status == "cancelled" else "의뢰 중지",
        }
    return out


@router.post("/dies/{task_id}/cost")
def die_cost(
    task_id: int,
    db: DB,
    option: str = Form(""),
    note: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """목형비 처리 결정 (12/23): 의뢰 없는 목형(수주 취소)도 여기서. 의뢰 화면과 같은 처리."""
    require_perm(auth, prod_perm.COST_DECIDE)
    task = db.get(PrepTask, task_id)
    if task is None or task.task_code != die.DIE:
        raise NotFoundError("목형 작업을 찾을 수 없어요.")
    die.decide_cost(db, task, option or None, note)
    return flash_redirect("/design/dies?tab=cost", "die_cost")


@router.post("/dies/layouts/{layout_id}")
def die_order(
    layout_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """목형 발주: 목형 의뢰의 확정 판 기준 (예전 화면 주소). 지금은 목형 작업 화면(판)에서."""
    require_perm(auth, prod_perm.DIE_ORDER)
    lay = db.get(Layout, layout_id)
    if lay is None:
        raise NotFoundError("판 구성을 찾을 수 없어요.")
    v = _order_values(db, data, cost_required=False)
    die.order_die(
        db,
        lay,
        partner_id=v["partner_id"],
        cost=v.get("cost"),
        due_date=v.get("due_date"),
        note=v.get("note"),
        design_file_id=_int(data.get("design_file_id")),
    )
    return flash_redirect("/design/dies?tab=waiting", "die_ordered")


@router.post("/dies/tasks/{task_id}/order")
def job_die_order(
    task_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """생산 확정 Job의 목형 발주 (의뢰 없이 확정된 판 구성, 12/17). 목형실."""
    require_perm(auth, prod_perm.DIE_ORDER)
    task = db.get(PrepTask, task_id)
    if task is None or task.task_code != die.DIE:
        raise NotFoundError("목형 준비 작업을 찾을 수 없어요.")
    v = _order_values(db, data, cost_required=True)
    tooling.order_job_die(
        db,
        task,
        partner_id=v["partner_id"],
        cost=v.get("cost"),
        due_date=v.get("due_date"),
        note=v.get("note"),
        design_file_id=_int(data.get("design_file_id")),
    )
    return flash_redirect("/design/dies?tab=waiting", "die_ordered")


@router.post("/dies/{task_id}/done")
def die_done(task_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    """목형 입고 → 목형 대장(MD) 등록. 입고는 생산관리 (12/24), 관리번호·보관 위치는 목형실."""
    require_perm(auth, prod_perm.DIE_RECEIVE)
    task = db.get(PrepTask, task_id)
    if task is None or task.task_code != die.DIE:
        raise NotFoundError("목형 작업을 찾을 수 없어요.")
    asset = die.receive_die(db, task)
    return flash_redirect(f"/masterdata/assets/{asset.id}", "die_done")


# ================================================================ 디자인실: 디자인 대장 (12/17)


@router.get("/register")
def register(
    request: Request,
    db: DB,
    q: str | None = None,
    view: str = "current",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """디자인 대장: 품목마다 사용 중 디자인 버전 (전체 = 지난 컨펌 버전까지)."""
    require_perm(auth, perm.DESIGN_VIEW)
    rows = dept.design_register(db, q=q, show_all=view == "all")
    ids = [r.design.id for r in rows]
    return render(
        templates,
        request,
        "design/register.html",
        {
            "page_title": "디자인 대장",
            "rows": rows,
            "q": q or "",
            "view": view,
            "rules": md_rules,
            "sales_rules": sales_rules,
            # 파일은 디자인 › 디자인 파일에서 올린다 (12/25). 대장은 지금 파일만 보여 준다
            "dfiles": dfiles.current_by_design(db, ids),
            "kinds": dfiles.KIND,
            "used": dept.orders_of_designs(db, ids),
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


# ================================================================ 출력실: 교정지 · CIP (12/25)


@router.get("/output")
def output_list(auth: AuthInfo = Depends(current_auth)) -> Response:
    """예전 출력 데이터 목록 → 교정지 (12/25 출력 메뉴 정리: 교정지·CIP 따로)."""
    require_perm(auth, perm.DESIGN_VIEW)
    return RedirectResponse("/design/proofs", status_code=303)


def _output_tab(tab: str | None) -> str:
    return tab if tab in dept.OUTPUT_TABS else "todo"


@router.get("/proofs")
def proof_list(
    request: Request,
    db: DB,
    q: str | None = None,
    tab: str | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """교정지: 컨펌·확정 디자인 버전마다 교정지 번호·별색 데이터를 줄 안에서 넣는다."""
    require_perm(auth, perm.DESIGN_VIEW)
    tab = _output_tab(tab)
    rows = dept.output_tab(dept.proof_rows(db, q), tab, lambda d: bool(d.proof_no))
    return render(
        templates,
        request,
        "design/proofs.html",
        {
            "page_title": "교정지",
            "rows": rows,
            "tab": tab,
            "tabs": dept.OUTPUT_TABS,
            "q": q or "",
            "can_output": auth.can(perm.DESIGN_OUTPUT),
            "back": f"/design/proofs?tab={tab}" + (f"&q={quote(q)}" if q else ""),
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


@router.get("/cip")
def cip_list(
    request: Request,
    db: DB,
    q: str | None = None,
    tab: str | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """CIP: 판배열(판 × 디자인 버전)마다 CIP 데이터를 줄 안에서 넣는다."""
    require_perm(auth, perm.DESIGN_VIEW)
    tab = _output_tab(tab)
    rows = dept.output_tab(dept.cip_rows(db, q), tab, lambda r: r.done)
    return render(
        templates,
        request,
        "design/cip.html",
        {
            "page_title": "CIP",
            "rows": rows,
            "tab": tab,
            "tabs": dept.OUTPUT_TABS,
            "q": q or "",
            "can_output": auth.can(perm.DESIGN_OUTPUT),
            "back": f"/design/cip?tab={tab}" + (f"&q={quote(q)}" if q else ""),
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


def _design(db: Session, design_id: int) -> Design:
    d = db.get(Design, design_id)
    if d is None:
        raise NotFoundError("디자인 작업을 찾을 수 없어요.")
    return d


@router.get("/output/{design_id}")
def output_detail(
    request: Request, design_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """디자인 작업 하나의 교정지 번호·별색과 판배열마다 CIP (12/14: 출력 메뉴로 분리)."""
    require_perm(auth, perm.DESIGN_VIEW)
    d = _design(db, design_id)
    return render(
        templates,
        request,
        "design/output_detail.html",
        {
            "page_title": f"교정지·CIP {d.code}",
            "d": d,
            "cips": [
                (lay, sales_svc.cip_of(db, lay.id, d.id)) for lay in sales_svc.design_layouts(db, d)
            ],
            "can_output": auth.can(perm.DESIGN_OUTPUT),
        },
    )


@router.post("/output/{design_id}")
def output_save(
    design_id: int,
    db: DB,
    proof_no: str | None = Form(None),
    spot_data: str | None = Form(None),
    back: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """교정지 번호·별색 데이터 (출력실). 교정지 목록에서 넣으면 그 목록으로."""
    require_perm(auth, perm.DESIGN_OUTPUT)
    d = _design(db, design_id)
    sales_svc.update_output_data(db, d, {"proof_no": proof_no or "", "spot_data": spot_data or ""})
    return flash_redirect(_back(back, f"/design/output/{design_id}"), "saved")


@router.post("/output/{design_id}/cip")
def cip_save(
    design_id: int,
    db: DB,
    layout_id: int = Form(...),
    data: str | None = Form(None),
    note: str | None = Form(None),
    back: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """CIP 데이터 (판배열 = 판 구성 × 디자인 작업, 출력실). CIP 목록에서 넣으면 그 목록으로."""
    require_perm(auth, perm.DESIGN_OUTPUT)
    sales_svc.save_cip(db, _design(db, design_id), layout_id, data, note=note)
    return flash_redirect(_back(back, f"/design/output/{design_id}"), "saved")
