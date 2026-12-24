"""디자인부 업무 화면 (12/14): 디자인실(인쇄 사양)·목형실(칼사이즈·목형 발주)·출력실(출력 데이터).

품목의 인쇄 사양·칼사이즈 확정과 목형 발주·입고는 기준정보가 아니라 여기서 한다.
"""

from typing import Any

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import files, setting
from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import permissions as md_perm
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item, Layout, Partner
from app.domain.production import die, tooling
from app.domain.production import permissions as prod_perm
from app.domain.production import rules as prod_rules
from app.domain.production.models import Job, PrepTask
from app.domain.sales import design_dept as dept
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
    "/sales/requests": "영업 의뢰 접수, 의뢰 제품·판 구성 요청값, 디자인 검토 회신",
    "/sales/designs": "디자인 작업(D01-00), 고객 컨펌",
    "/design/register": "컨펌·확정된 디자인 버전, 컨펌 파일·교정지 번호",
    "/design/print": "인쇄 방식·도수 요청값 → 확정값",
    "/sales/tooling": "박·형압판·수지판 발주·입고 (영업 업무, 추가 역할)",
    "/masterdata/layouts": "같은 고객·유형·원지·원단·공정끼리 판 구성, 사용률",
    "/design/blanks": "칼사이즈 확정, 판 구성별 목형 상태",
    "/design/dies": "판 구성마다 목형 발주·입고",
    "/masterdata/assets": "목형 ID·관리번호·보관 위치",
    "/masterdata/plate-assets": "박·형압판·수지판 ID·관리번호·보관 위치 (영업 업무, 추가 역할)",
    "/production/plates": "인쇄 계획 순서대로 판 필요 시각(인쇄 시작 − 소부 리드타임)순",
    "/design/output": "교정지 번호·별색 데이터·CIP",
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
            "requests": md.change_requests(db, item, "print"),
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
    return flash_redirect(f"/design/print/{item_id}", "print_confirmed")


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
    item_id: int, db: DB, reason: str = Form(""), auth: AuthInfo = Depends(current_auth)
) -> Response:
    """인쇄 사양 확정 해제 (사유): 다시 영업이 고칠 수 있다 (12/18)."""
    item = _product(db, item_id)
    if not can_unconfirm(auth, item, "print"):
        require_perm(auth, md_perm.DESIGN_UNCONFIRM)  # 권한 없음 응답
    md.unconfirm(db, item, "print", reason)
    return flash_redirect(f"/design/print/{item_id}", "unconfirmed")


# ================================================================ 목형실: 칼사이즈


@router.get("/blanks")
def blank_list(
    request: Request, db: DB, view: str = "open", auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.DESIGN_VIEW)
    rows = dept.blank_queue(db, show_all=view == "all")
    return render(
        templates,
        request,
        "design/blank_list.html",
        {"page_title": "칼사이즈 확정", "rows": rows, "view": view},
    )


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
            "requests": md.change_requests(db, item, "blank"),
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
    values: dict[str, Any] = {}
    for f in md_rules.BLANK_FIELDS:
        raw = str(data.get(f) or "").strip()
        values[f] = md.mm(raw, md_rules.FIELD_LABELS[f]) if raw else None
    for f in ("length", "width", "height"):  # 박스 규격도 목형실이 고쳐서 확정 (12/18)
        raw = str(data.get(f) or "").strip()
        if raw:
            values[f] = md.mm(raw, md_rules.FIELD_LABELS.get(f, f))
    for f in md.SHEET_SIZE_FIELDS:  # 원지·원단 규격 (12/20)
        raw = str(data.get(f) or "").replace(",", "").strip()
        if raw:
            if not raw.isdigit():
                raise BusinessError(f"{md_rules.FIELD_LABELS[f]}은(는) mm 정수로 넣어 주세요.")
            values[f] = int(raw)
    md.confirm_blank(db, _product(db, item_id), values, data.get("reason"))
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


@router.get("/dies")
def die_list(
    request: Request, db: DB, view: str = "open", auth: AuthInfo = Depends(current_auth)
) -> Response:
    # 목형비 처리 결정권자(영업리더·경리리더)도 연다 (12/23): 결정 대기 목형이 여기 모인다
    require_perm(auth, perm.DESIGN_VIEW, prod_perm.COST_DECIDE)
    board = dept.die_board(db, show_done=view == "all")
    partners = list(
        db.scalars(
            select(Partner)
            .where(Partner.kind.in_(("outsource", "both")), Partner.is_active.is_(True))
            .order_by(Partner.code)
        )
    )
    cost_tasks = die.pending_cost_decisions(db)
    # 생산 확정 Job의 목형 (의뢰 없이, 12/17)과 금액 기본값 (목형 단가)
    job_dies = tooling.job_die_tasks(db)
    jobs = {t.id: db.get(Job, t.job_id) for t in job_dies}
    prices = {
        f"lay-{lay.id}": tooling.price_table(db, "die", partners, lay) for lay in board.to_order
    }
    for t in job_dies:
        job = jobs[t.id]
        if job is not None:
            prices[f"task-{t.id}"] = tooling.price_table(db, "die", partners, job.layout)
    return render(
        templates,
        request,
        "design/dies.html",
        {
            "page_title": "목형 발주",
            "board": board,
            "view": view,
            "die_partners": partners,
            "job_dies": job_dies,
            "jobs": jobs,
            "prices": prices,
            "can_order": auth.can(prod_perm.DIE_ORDER),
            "can_done": auth.can(prod_perm.DIE_RECEIVE),
            "cost_tasks": cost_tasks,
            "cost_ctx": _cost_ctx(db, cost_tasks),
            "can_decide": auth.can(prod_perm.COST_DECIDE),
            "cost_options": prod_rules.COST_OPTION,
            "default_cost_option": setting.get(db, setting.DIE_COST_OPTION),
        },
    )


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
    return flash_redirect("/design/dies", "die_cost")


@router.post("/dies/layouts/{layout_id}")
def die_order(
    layout_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """목형 발주: 디자인 의뢰의 확정 판 구성 기준. 발주하면 판 구성이 잠긴다."""
    require_perm(auth, prod_perm.DIE_ORDER)
    lay = db.get(Layout, layout_id)
    if lay is None:
        raise NotFoundError("판 구성을 찾을 수 없어요.")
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
        lay,
        partner_id=v["partner_id"],
        cost=v.get("cost"),
        due_date=v.get("due_date"),
        note=v.get("note"),
    )
    return flash_redirect("/design/dies", "die_ordered")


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
    fields = [
        Field("partner_id", "목형 업체", "ref", required=True, ref=Ref(Partner)),
        Field("cost", "목형비", "decimal", required=True),
        Field("due_date", "입고 예정일", "date"),
        Field("note", "메모"),
    ]
    try:
        v = parse_row(db, None, data, fields, partial=False)
    except FieldErrors as e:
        raise BusinessError(" / ".join(e.errors.values())) from e
    tooling.order_job_die(
        db,
        task,
        partner_id=v["partner_id"],
        cost=v.get("cost"),
        due_date=v.get("due_date"),
        note=v.get("note"),
    )
    return flash_redirect("/design/dies", "die_ordered")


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
            "can_upload": auth.can(perm.DESIGN_EDIT),
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


@router.post("/register/{design_id}/file")
def register_file(
    design_id: int,
    db: DB,
    file: UploadFile | None = File(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """디자인 대장: 디자인 파일(원본 데이터) 올리기·바꾸기 (12/22). 디자인 작업 권한."""
    require_perm(auth, perm.DESIGN_EDIT)
    d = _design(db, design_id)
    if file is None or not file.filename:
        raise BusinessError("파일을 골라 주세요.")
    obj = files.store(db, file.file, file.filename, "design", file.content_type)
    sales_svc.set_design_file(db, d, obj)
    return flash_redirect("/design/register", "design_file")


# ================================================================ 출력실: 출력 데이터


@router.get("/output")
def output_list(
    request: Request, db: DB, view: str = "open", auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.DESIGN_VIEW)
    rows = dept.output_queue(db, show_all=view == "all")
    return render(
        templates,
        request,
        "design/output.html",
        {"page_title": "출력 데이터", "rows": rows, "view": view},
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
            "page_title": f"출력 데이터 {d.code}",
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
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """교정지 번호·별색 데이터 (출력실)."""
    require_perm(auth, perm.DESIGN_OUTPUT)
    d = _design(db, design_id)
    sales_svc.update_output_data(db, d, {"proof_no": proof_no or "", "spot_data": spot_data or ""})
    return flash_redirect(f"/design/output/{design_id}", "saved")


@router.post("/output/{design_id}/cip")
def cip_save(
    design_id: int,
    db: DB,
    layout_id: int = Form(...),
    data: str | None = Form(None),
    note: str | None = Form(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """CIP 데이터 (판배열 = 판 구성 × 디자인 작업, 출력실)."""
    require_perm(auth, perm.DESIGN_OUTPUT)
    sales_svc.save_cip(db, _design(db, design_id), layout_id, data, note=note)
    return flash_redirect(f"/design/output/{design_id}#cip", "saved")
