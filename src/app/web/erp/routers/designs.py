"""디자인 작업(PP01) 화면 (설계서 10.2).

목록(컨펌 기한순) → 시안 발송 → 고객 회신(수정 요청/컨펌) → 확정.
"""

from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse, Response, StreamingResponse
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core import clock, files, setting
from app.core.auth.models import AppUser
from app.core.auth.service import AuthInfo, ForbiddenError
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import permissions as md_perm
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Customer, Item
from app.domain.masterdata.rules import FIELD_LABELS, PRINT_FIELDS, PRINT_METHOD, SPEC_CATEGORIES
from app.domain.sales import design_files as dfiles
from app.domain.sales import permissions as perm
from app.domain.sales import request as req_svc
from app.domain.sales import rules
from app.domain.sales import service as svc
from app.domain.sales.models import Design, DesignRequest, DesignRequestItem
from app.web.erp import stats
from app.web.erp.masters.engine import Field, FieldErrors, display_value, parse_row
from app.web.erp.masters.specs import PRODUCT, item_fields
from app.web.erp.routers.design_dept import can_unconfirm
from app.web.erp.routers.masters import field_options, flash_redirect, form_dict, require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render


def _request_of(db: Session, d: Design) -> DesignRequest | None:
    if d.request_item_id is None:
        return None
    ri = db.get(DesignRequestItem, d.request_item_id)
    return db.get(DesignRequest, ri.request_id) if ri else None


router = APIRouter(prefix="/sales/designs")

# 인쇄 사양은 디자인(DESIGN_EDIT), 디자인비·청구는 영업(견적 권한)이 고친다 (12/15)
SPEC_FIELDS = [
    Field("source", "출처", "choice", required=True, choices=rules.DESIGN_SOURCE),
    Field("due_date", "희망 납기", "date", help="컨펌 대기 경고의 기준"),
    Field("print_method", "인쇄 방식", "choice", choices=PRINT_METHOD),
    Field("front_colors", "앞면 도수", "int"),
    Field("front_spot", "앞면 별색", "int"),
    Field("back_colors", "뒷면 도수", "int"),
    Field("back_spot", "뒷면 별색", "int"),
    Field("spot_numbers", "별색 번호"),
    Field("finishing", "후가공 위치", help="박·형압·코팅 위치"),
    Field("change_summary", "바뀐 내용", help="이전 버전 대비"),
    Field("note", "비고", "textarea"),
]
FEE_FIELDS = [
    Field("design_fee", "디자인비(원)", "decimal"),
]
NEW_FIELDS = [
    Field("item_id", "품목", "ref", required=True, ref=PRODUCT, help="번호 = 품목코드-Dnn"),
    *SPEC_FIELDS[:2],
    *FEE_FIELDS,
    SPEC_FIELDS[-1],
]


def _file_ids(d: Design) -> set[int]:
    """이 디자인의 파일: 진행 현황 로그(예전)·시안 발송(포털)·컨펌본(게시판·파일 카드 포함)."""
    ids = {p.file_id for p in d.proofs if p.file_id} | {lg.file_id for lg in d.logs if lg.file_id}
    return ids | {f for f in (d.confirmed_file_id,) if f}


def _design(db: Session, design_id: int) -> Design:
    d = db.get(Design, design_id)
    if d is None:
        raise NotFoundError("디자인을 찾을 수 없어요.")
    return d


# 디자인 작업 목록 탭 (12/25): 제품(디자인 작업)마다 한 줄, 출처만 표시
TABS = rules.DESIGN_TABS
TAB_STATUS = rules.DESIGN_TAB_STATUS
DONE_DAYS = rules.DESIGN_DONE_DAYS


def _design_query(who: str, user_id: int | None, q: str | None) -> Any:
    stmt = select(Design).join(Item).outerjoin(Customer, Item.customer_id == Customer.id)
    if who == "mine":
        stmt = stmt.where(Design.designer_id == user_id)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(Design.code.ilike(like), Item.name.ilike(like), Customer.name.ilike(like))
        )
    return stmt


def _new_rows(db: Session, q: str | None) -> list[tuple[DesignRequest, DesignRequestItem]]:
    """새 의뢰: 아직 접수하지 않은 디자인 의뢰의 제품."""
    stmt = (
        select(DesignRequest, DesignRequestItem)
        .join(DesignRequestItem, DesignRequestItem.request_id == DesignRequest.id)
        .join(Item, Item.id == DesignRequestItem.item_id)
        .outerjoin(Customer, Customer.id == DesignRequest.customer_id)
        .where(DesignRequest.kind == "design", DesignRequest.status == "submitted")
    )
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(DesignRequest.code.ilike(like), Item.name.ilike(like), Customer.name.ilike(like))
        )
    order = (DesignRequest.due_date.nulls_last(), DesignRequest.id, DesignRequestItem.seq)
    return [(r, ri) for r, ri in db.execute(stmt.order_by(*order)).all()]


def _tab_filter(stmt: Any, tab: str) -> Any:
    if tab == "done":
        since = clock.now() - timedelta(days=DONE_DAYS)
        return stmt.where(Design.status.in_(TAB_STATUS["done"]), Design.updated_at >= since)
    if tab in TAB_STATUS:
        return stmt.where(Design.status.in_(TAB_STATUS[tab]))
    return stmt


@router.get("")
def list_designs(
    request: Request,
    db: DB,
    q: str | None = None,
    tab: str | None = None,
    status: str | None = None,
    who: str | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """디자인 작업 (12/25 디자인 메뉴 정리): 의뢰 받기 → 접수 → 작업(시안·컨펌) → 확정을
    이 메뉴 하나에서. 제품(디자인 작업)마다 한 줄, 「출처」에 의뢰 번호·고객 제공 등.

    status를 주면 그 상태만 (탭 지표에서 누를 때).
    who: mine = 나에게 할당된 작업만(디자인 작업 권한이 있으면 기본), all = 전체 (12/15)."""
    require_perm(auth, perm.DESIGN_VIEW)
    return _list_page(request, db, auth, q, tab, status, who)


def _list_page(
    request: Request,
    db: Session,
    auth: AuthInfo,
    q: str | None,
    tab: str | None,
    status: str | None,
    who: str | None,
    toast: str | None = None,
) -> Response:
    who = stats.who_of({"who": who or ""}, auth.can, perm.DESIGN_EDIT)
    if tab not in TABS:  # 처음 열면 할 일부터 (12/28): 새 의뢰가 있으면 새 의뢰, 없으면 작업 중
        tab = "new" if not status and _new_rows(db, None) else "working"
    new_rows = _new_rows(db, q) if tab == "new" else []
    designs: list[Design] = []
    if tab != "new":
        stmt = _design_query(who, auth.user_id, q)
        if status in rules.DESIGN_STATUS:
            stmt = stmt.where(Design.status == status)
        else:
            stmt = _tab_filter(stmt, tab)
        designs = list(
            db.scalars(stmt.order_by(Design.due_date.nulls_last(), Design.id.desc()).limit(300))
            .unique()
            .all()
        )
    lead = setting.get(db, setting.DESIGN_CONFIRM_LEAD_DAYS)
    return render(
        templates,
        request,
        "sales/designs/list.html",
        {
            "page_title": "디자인 작업",
            "designs": designs,
            "new_rows": new_rows,
            "tab": tab,
            "tabs": TABS,
            "q": q or "",
            "who": who,
            "designer_names": dict(
                db.execute(
                    select(AppUser.id, AppUser.name).where(
                        AppUser.id.in_({d.designer_id for d in designs if d.designer_id})
                    )
                ).all()
            ),
            "status": status if status in rules.DESIGN_STATUS else "",
            "rules": rules,
            "lead": lead,
            "deadline": {d.id: svc.confirm_deadline(d, lead) for d in designs},
            "alerts": {d.id: svc.design_alert(db, d) for d in designs},
            "origins": {d.id: _origin(db, d) for d in designs},
            "can_edit": auth.can(perm.DESIGN_EDIT),
            "can_accept": auth.can(perm.REQUEST_ACCEPT),
            "can_fix": auth.can(perm.DESIGN_CONFIRM),
            # 줄의 다음 할 일 버튼은 담당자·디자인리더만 (12/28)
            "workable": {d.id: can_work(d, auth) for d in designs},
            "designer_choices": req_svc.designer_choices(db) if tab == "new" else [],
            "list_states": stats.list_filters(
                db,
                "/sales/designs",
                {"tab": tab, "who": who, "status": status or ""},
                auth.can,
                auth.user_id,
            ),
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
        toast=toast,
    )


def _origin(db: Session, d: Design) -> tuple[str, str | None]:
    """출처 표시: 의뢰 번호(링크) 또는 고객 제공·사내·외주 디자인."""
    req = _request_of(db, d)
    if req is not None:
        return (req.code, f"/sales/requests/{req.id}")
    return (rules.DESIGN_SOURCE.get(d.source, d.source), None)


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
            "page_title": "디자인 의뢰",
            "action": "/sales/designs/new",
            "desc": "품목코드가 먼저 있어야 해요 (디자인 번호 = 품목코드-Dnn). "
            "인쇄 사양은 품목 값을 가져와요.",
            "fields": NEW_FIELDS,
            "values": values or {"source": "inhouse"},
            "errors": errors or {},
            "options": field_options(db, NEW_FIELDS),
        },
        status_code=status_code,
        block="form" if errors else "content",
    )


@router.get("/new")
def new_design(
    request: Request, db: DB, item: str | None = None, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """디자인 의뢰는 영업 › 디자인 의뢰로 (12/28): 제품을 골라 디자인부에 의뢰한다."""
    require_perm(auth, perm.DESIGN_VIEW)
    target = "/sales/requests/new" + (f"?item={quote(item)}" if item else "")
    return RedirectResponse(target, status_code=303)


@router.post("/new")
def create_design(
    request: Request,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.DESIGN_EDIT)
    try:
        values = parse_row(db, None, data, NEW_FIELDS, partial=False)
    except FieldErrors as e:
        return _new_page(request, db, data, e.errors, status_code=422)
    d = svc.create_design(db, values)
    return flash_redirect(f"/sales/designs/{d.id}", "created")


def _detail(
    request: Request,
    db: Session,
    d: Design,
    auth: AuthInfo,
    *,
    errors: dict[str, str] | None = None,
    status_code: int = 200,
    toast: str | None = None,
    tab: str = "work",
) -> Response:
    open_ = d.status not in ("fixed", "stopped")
    work = can_work(d, auth)  # 지정된 담당자·디자인리더만 고친다 (12/28)
    editable = open_ and work
    file_ids = _file_ids(d)
    quote = svc.quote_of_design(db, d)
    request_ = _request_of(db, d)
    return render(
        templates,
        request,
        "sales/designs/detail.html",
        {
            "request_": request_,
            # 견적이 실주되면 중지할지 묻는다 (12/16)
            "quote": quote,
            "quote_lost": quote is not None and quote.status == "lost" and open_,
            "designer": db.get(AppUser, d.designer_id) if d.designer_id else None,
            "page_title": d.code,
            # 진행 현황은 탭으로 나눈다 (12/28)
            "tab": tab if tab in ("work", "log") else "work",
            "d": d,
            "rules": rules,
            "fields": SPEC_FIELDS,
            "values": {
                f.name: display_value(db, f, getattr(d, f.name)) for f in SPEC_FIELDS + FEE_FIELDS
            },
            "errors": errors or {},
            "options": field_options(db, SPEC_FIELDS + FEE_FIELDS),
            "editable": editable,
            "fee_fields": FEE_FIELDS,
            # 디자인비는 디자인이 작업 중에, 청구 방식은 영업이 (12/16)
            "fee_amount_editable": _fee_editable(d, auth),
            # 진행 현황·컨펌·확정도 담당자·디자인리더 (12/28)
            "can_log": d.status != "stopped" and work,  # 확정 뒤에도 기록 (12/28)
            "designer_only": not work and d.designer_id is not None,
            # 컨펌한 고객 담당자 (12/28): 고객 정보의 담당에서 고른다. 기본은 의뢰의 고객 담당자
            "contacts": req_svc.contact_choices(db, d.item.customer_id),
            "confirm_contact": (request_.contact_name if request_ else None)
            or req_svc.default_contact(db, d.item.customer_id, "design"),
            "can_customer_confirm": work and d.status in rules.DESIGN_ACTIONS["confirm"][0],
            "can_edit": work,
            "can_confirm": work,
            "version_kinds": svc.DESIGN_VERSION_KINDS,
            "alert": svc.design_alert(db, d),
            "deadline": svc.confirm_deadline(d, setting.get(db, setting.DESIGN_CONFIRM_LEAD_DAYS)),
            "files": {
                f.id: f
                for f in db.scalars(
                    select(files.FileObject).where(files.FileObject.id.in_(file_ids))
                )
            },
            "versions": db.scalars(
                select(Design).where(Design.item_id == d.item_id).order_by(Design.version)
            ).all(),
            # 파일 (12/25): 의뢰의 고객 파일 + 이 버전의 디자인·후가공 금형·기타
            "dfiles": dfiles.of_design(db, d),
            "file_kinds": dfiles.KIND,
            "upload_kinds": {k: dfiles.KIND[k] for k in dfiles.DESIGN_KINDS},
            "max_mb": dfiles.max_bytes(db) // (1024 * 1024),
            # 확정 = 인쇄 사양 확정 (12/25): 판의 코팅·후가공도 이 화면에서 보고 고쳐 확정
            **_print_ctx(db, d, auth),
        },
        status_code=status_code,
        block="design_body" if request.headers.get("HX-Target") == "design-body" else "content",
        toast=toast,
    )


FINISH = ("coating", "finishes")


def _print_ctx(db: Session, d: Design, auth: AuthInfo) -> dict[str, Any]:
    item = d.item
    if item.category not in SPEC_CATEGORIES:
        return {"finish_fields": [], "print_item": None}
    finish = [f for f in item_fields(item.category) if f.name in FINISH]
    return {
        "print_item": item,
        "print_labels": {f: FIELD_LABELS.get(f, f) for f in PRINT_FIELDS},
        "print_fields": PRINT_FIELDS,
        "finish_fields": finish,
        "finish_values": {f.name: display_value(db, f, getattr(item, f.name)) for f in finish},
        "finish_options": field_options(db, finish),
        "can_print_confirm": auth.can(md_perm.PRINT_CONFIRM),
        "can_unconfirm": can_unconfirm(auth, item, "print"),
        "plate_users": md.plate_users(db, item.base_layout_id),
        "print_method_names": PRINT_METHOD,
    }


@router.get("/{design_id}")
def design_detail(
    request: Request,
    design_id: int,
    db: DB,
    tab: str = "work",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    # 컨펌 기록·확정(영업)도 연다: 확정 버튼이 이 화면에 있고 디자인비·팀 알림이 여기로 온다 (12/23)
    require_perm(auth, perm.DESIGN_VIEW, perm.DESIGN_CONFIRM)
    return _detail(request, db, _design(db, design_id), auth, tab=tab)


@router.post("/{design_id}")
def update_design(
    request: Request,
    design_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    d = _design(db, design_id)
    require_work(db, d, auth)
    try:
        values = parse_row(db, None, data, SPEC_FIELDS, partial=False)
    except FieldErrors as e:
        return _detail(request, db, d, auth, errors=e.errors, status_code=422)
    svc.update_design(db, d, values)
    return _detail(request, db, d, auth, toast="저장했어요")


@router.post("/{design_id}/fee")
def update_fee(
    request: Request,
    design_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """디자인비 금액은 디자인이 작업 중에 남긴다. 청구 금액·방식은 영업이 견적·고객 발주 줄에서
    정한다 (12/24 준비비 한 번): 여기 금액은 그 줄의 참고 값."""
    d = _design(db, design_id)
    if not _fee_editable(d, auth):
        require_work(db, d, auth)  # 권한 없음 → 403
        raise BusinessError("확정·중지된 디자인은 디자인비를 고칠 수 없어요.")
    try:
        values = parse_row(db, None, data, FEE_FIELDS, partial=False)
    except FieldErrors as e:
        return _detail(request, db, d, auth, errors=e.errors, status_code=422)
    svc.set_design_fee(db, d, values.get("design_fee") or Decimal(0))
    return _detail(request, db, d, auth, toast="디자인비를 저장했어요")


def can_work(d: Design, auth: AuthInfo) -> bool:
    """지정된 담당자와 디자인리더 (12/28). 담당자가 없으면 디자인 작업 권한자 누구나."""
    return svc.can_work_design(
        d, auth.user_id, auth.can(perm.DESIGN_EDIT), auth.can(perm.DESIGN_LEAD)
    )


def require_work(db: Session, d: Design, auth: AuthInfo) -> None:
    if can_work(d, auth):
        return
    who = db.get(AppUser, d.designer_id) if d.designer_id else None
    raise ForbiddenError(
        f"담당자 {who.name}와 디자인리더만 처리해요." if who else "디자인 작업 권한이 없어요."
    )


def _fee_editable(d: Design, auth: AuthInfo) -> bool:
    """디자인비 금액: 담당자·디자인리더, 확정 전."""
    return d.status not in ("fixed", "stopped") and can_work(d, auth)


def _upload(db: Session, file: UploadFile | None) -> files.FileObject | None:
    if file is None or not file.filename:
        return None
    return files.store(db, file.file, file.filename, "design", file.content_type)


@router.post("/{design_id}/confirm")
def customer_confirm(
    design_id: int,
    db: DB,
    confirmed_by_name: str = Form(""),
    note: str = Form(""),
    file: UploadFile | None = File(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """고객 컨펌: 컨펌자·일시·컨펌본 파일을 고정 (인쇄 사고 때 근거)."""
    d = _design(db, design_id)
    require_work(db, d, auth)
    svc.confirm_design(db, d, confirmed_by_name, file=_upload(db, file), note=note)
    return flash_redirect(f"/sales/designs/{design_id}", "design_confirmed")


@router.post("/{design_id}/fix")
def fix(
    design_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """디자인 확정 = 인쇄 사양 확정 (12/25): 디자인비를 남기고, 디자인의 인쇄 방식·도수와
    이 화면에서 고친 판의 코팅·후가공으로 품목(판) 인쇄 사양을 확정한다."""
    d = _design(db, design_id)
    require_work(db, d, auth)
    text = str(data.get("design_fee") or "").replace(",", "").strip()
    try:
        fee = Decimal(text) if text else None
    except InvalidOperation as e:
        raise BusinessError("디자인비는 숫자로 넣어 주세요.") from e
    finish = {f: str(data.get(f) or "").strip() or None for f in FINISH if f in data}
    svc.fix_design(db, d, fee, finish=finish)
    return flash_redirect(f"/sales/designs/{design_id}", "fix")


@router.post("/{design_id}/new-version")
def new_version(
    design_id: int,
    db: DB,
    change_summary: str | None = Form(None),
    kind: str = Form("internal"),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    d = _design(db, design_id)
    require_work(db, d, auth)
    new = svc.new_design_version(db, d, change_summary, kind)
    return flash_redirect(f"/sales/designs/{new.id}", "created")


@router.get("/{design_id}/files/{file_id}")
def download(
    design_id: int, file_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.DESIGN_VIEW, perm.DESIGN_CONFIRM)
    d = _design(db, design_id)
    if file_id not in _file_ids(d):
        raise NotFoundError("이 디자인의 시안 파일이 아니에요.")
    obj, fh = files.open_for_download(db, file_id, purpose=f"디자인 시안 {d.code}")
    return StreamingResponse(
        fh,
        media_type=obj.content_type or "application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(obj.original_name)}"},
    )


@router.post("/{design_id}/{action}")
async def transition(
    request: Request, design_id: int, action: str, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """작업 시작(start) · 확정(fix) · 중지(stop).
    디자인 작업 목록에서 누르면(from_list, 12/26) 목록을 그 자리에서 새로 그린다."""
    d = _design(db, design_id)
    require_work(db, d, auth)
    svc.transition_design(db, d, action)
    form = await request.form()
    if request.headers.get("HX-Request") and form.get("from_list"):
        f = {k: str(form.get(k) or "") or None for k in ("q", "tab", "status", "who")}
        done = LIST_DONE.get(action, "바꿨어요")
        return _list_page(request, db, auth, toast=f"{d.item.name} {done}", **f)
    return flash_redirect(f"/sales/designs/{design_id}", action)


LIST_DONE = {"start": "작업을 시작했어요", "stop": "디자인 작업을 중지했어요"}
