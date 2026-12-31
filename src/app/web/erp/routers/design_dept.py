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
from app.domain.masterdata import dielines
from app.domain.masterdata import permissions as md_perm
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item, Layout, Partner
from app.domain.production import die, tooling
from app.domain.production import permissions as prod_perm
from app.domain.production import rules as prod_rules
from app.domain.production.models import Job, PrepTask
from app.domain.sales import design_dept as dept
from app.domain.sales import design_files as dfiles
from app.domain.sales import die_files
from app.domain.sales import permissions as perm
from app.domain.sales import rules as sales_rules
from app.domain.sales import service as sales_svc
from app.domain.sales.models import Design, DesignRequest
from app.web.erp import nav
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
    parts: dict[str, list[nav.NavItem]] = {}
    for g in (g for s in nav.NAV for g in s.groups if g.label in ("디자인", "목형", "출력")):
        for i in g.items:  # 12/29: 디자인·목형·출력이 대메뉴 셋으로 나뉨
            if not i.hidden and nav.allowed(auth, i.perm):
                parts.setdefault(g.label, []).append(i)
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
    "/design/register": "확정된 디자인과 파일·쓰인 발주서",
    "/design/files": "고객 파일·디자인 파일·후가공 금형 파일을 한곳에서",
    "/design/print": "인쇄 방식·도수 요청값 → 확정값",
    "/sales/tooling": "박·형압판·수지판 발주·입고 (영업 업무, 추가 역할)",
    "/masterdata/layouts": "같은 고객·유형·원지·원단·공정끼리 판 구성, 사용률",
    "/design/dies": "새 의뢰 접수 → 칼사이즈 → 기존 목형 연결·신규 발주 = 확정, 판마다 한 줄",
    "/design/die-files": "고객 도면·판배열 파일·칼선 도면을 판마다",
    "/masterdata/assets": "목형 ID·관리번호·보관 위치, 판·파일·쓰인 Job",
    "/masterdata/plate-assets": "박·형압판·수지판 ID·관리번호·보관 위치 (영업 관리, 디자인 조회)",
    "/production/plates": "출력 작업: 인쇄 계획 순서대로 판 필요 시각순",
    "/production/plates/usage": "기간별로 대국전·하드롱 판을 몇 개 썼는지",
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
    """목형 작업 (12/29): 목형 제작만. 의뢰(칼선의 목형 의뢰·생산 확정 Job의 목형) → 발주(칼선 잠김)
    → 입고(생산관리) → 목형 대장·칼선에 연결. 칼선 확정은 칼선 작업에서.
    목형비 처리 결정(영업리더·경리리더)도 이 화면 「목형비 결정」."""
    require_perm(auth, perm.DESIGN_VIEW, prod_perm.COST_DECIDE)
    cost_tasks = die.pending_cost_decisions(db)
    all_rows = dept.die_rows(db, q)
    if tab not in (*dept.DIE_TABS, "cost"):
        if cost_tasks and not auth.can(perm.DESIGN_VIEW):
            tab = "cost"
        else:
            tab = "request" if dept.die_tab_rows(all_rows, "request") else "waiting"
    rows = dept.die_tab_rows(all_rows, tab) if tab != "cost" else []
    to_order = [r for r in rows if r.stage == "request"]
    partners = _die_partners(db) if to_order else []
    return render(
        templates,
        request,
        "design/dies.html",
        {
            "page_title": "목형 작업",
            "rows": rows,
            "tab": tab,
            "tabs": dept.DIE_TABS,
            "counts": dept.die_counts(all_rows),
            "q": q or "",
            "die_partners": partners,
            "prices": {
                r.dieline.id: tooling.price_table(db, "die", partners, _price_layout(db, r))
                for r in to_order
            },
            "cutlines": {
                r.dieline.id: die_files.cutline_choices(db, r.dieline.id) for r in to_order
            },
            "blank": dielines.blank_text,
            "partner_names": {p.id: p.name for p in db.scalars(select(Partner))},
            "can_order": auth.can(prod_perm.DIE_ORDER),
            "cost_tasks": cost_tasks if tab == "cost" else [],
            "cost_count": len(cost_tasks),
            "cost_ctx": _cost_ctx(db, cost_tasks) if tab == "cost" else {},
            "can_decide": auth.can(prod_perm.COST_DECIDE),
            "cost_options": prod_rules.COST_OPTION,
            "default_cost_option": setting.get(db, setting.DIE_COST_OPTION),
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


def _price_layout(db: DB, row: dept.DieRow) -> Layout | None:
    """목형 단가표에 쓰는 판 (판배열의 첫 판, 없으면 칼사이즈만으로)."""
    lays = dielines.layouts_of(db, row.dieline)
    return lays[0] if lays else None


@router.post("/dies/dielines/{dieline_id}/order")
def dieline_order(
    dieline_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """목형 발주 (목형실): 확정한 판배열에서. 발주하면 판배열(그 판배열의 판도)이 잠긴다.
    생산 확정 Job의 목형 작업이 있으면 그 작업을 발주한다."""
    require_perm(auth, prod_perm.DIE_ORDER)
    dl = dielines.get(db, dieline_id)
    task = die.active_die(db, dieline_id=dl.id)
    if task is not None and task.status == "open" and task.job_id:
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
    else:
        v = _order_values(db, data, cost_required=False)
        die.order_dieline(
            db,
            dl,
            partner_id=v["partner_id"],
            cost=v.get("cost"),
            due_date=v.get("due_date"),
            note=v.get("note"),
            design_file_id=_int(data.get("design_file_id")),
            need=str(data.get("need") or "new"),
        )
    return flash_redirect("/design/dies?tab=waiting", "die_ordered")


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
    """결정 대기 목형마다: 왜 결정하는지(의뢰 중지·발주서 취소)와 연결된 의뢰·Job·발주서."""
    out: dict[int, dict[str, Any]] = {}
    for t in tasks:
        job = db.get(Job, t.job_id) if t.job_id else None
        req = db.get(DesignRequest, t.request_id) if t.request_id else None
        out[t.id] = {
            "job": job,
            "order": job.order if job else None,
            "req": req,
            "layout": db.get(Layout, t.layout_id) if t.layout_id else None,
            "why": "발주서 취소" if job is not None and job.status == "cancelled" else "의뢰 중지",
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
    """목형비 처리 결정 (12/23): 의뢰 없는 목형(발주서 취소)도 여기서. 의뢰 화면과 같은 처리."""
    require_perm(auth, prod_perm.COST_DECIDE)
    task = db.get(PrepTask, task_id)
    if task is None or task.task_code != die.DIE:
        raise NotFoundError("목형 작업을 찾을 수 없어요.")
    die.decide_cost(db, task, option or None, note)
    return flash_redirect("/design/dies?tab=cost", "die_cost")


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
