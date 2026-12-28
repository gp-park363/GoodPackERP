"""디자인 › 목형 › 칼선 작업 · 칼선 대장 (12/29 흐름 개편 1단계, 개발 현황 14.3.2).

칼선 = 구성(제품·조) · 칼사이즈 · 시트 크기 · 판배열·칼선 도면 · 목형.
영업이 칼선 의뢰 → 목형실 접수 → 작업 → 칼선 확정 (목형 없어도). 확정한 칼선은 칼선 대장에 남는다.
기존 목형 연결은 칼선 화면에서, 목형 제작(발주·입고)은 목형 작업에서.
"""

from typing import Any

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy import select

from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError
from app.domain.masterdata import dielines
from app.domain.masterdata import permissions as md_perm
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Dieline, Item
from app.domain.production import die
from app.domain.production import permissions as prod_perm
from app.domain.production import rules as prod_rules
from app.domain.sales import design_dept as dept
from app.domain.sales import design_files as dfiles
from app.domain.sales import die_files
from app.domain.sales import permissions as perm
from app.domain.sales import request as req_svc
from app.domain.sales.models import DesignRequest, DesignRequestItem
from app.web.erp.masters.engine import customer_products
from app.web.erp.routers.die_files import upload_file
from app.web.erp.routers.masters import flash_redirect, require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB, form_dict
from app.web.shared.templating import render

router = APIRouter(prefix="/design/dielines")

WORK = perm.DIE_REQUEST_ACCEPT  # 목형실: 칼선 의뢰 접수·작업·확정
FILES = (md_perm.LAYOUT_EDIT, perm.DIE_REQUEST_ACCEPT)
STATUS_CHIP = {"draft": "orange", "confirmed": "green", "stopped": "grey"}


def _safe(back: str, default: str) -> str:
    return back if back.startswith("/") and not back.startswith("//") else default


def _back(dl: Dieline, data: dict[str, Any] | str, key: str) -> Response:
    raw = data.get("back", "") if isinstance(data, dict) else data
    return flash_redirect(_safe(str(raw or ""), f"/design/dielines/{dl.id}"), key)


# ================================================================ 칼선 대장


@router.get("")
def register(
    request: Request,
    db: DB,
    q: str | None = None,
    status: str = "live",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """칼선 대장: 고객·제품·코드로 찾기. 지난 버전·중지도 볼 수 있다."""
    require_perm(auth, perm.DESIGN_VIEW, perm.VIEW)
    rows = dielines.search(db, q, status=status if status != "all" else None)
    return render(
        templates,
        request,
        "design/dielines.html",
        {
            "page_title": "칼선 대장",
            "rows": rows,
            "q": q or "",
            "status": status,
            "statuses": {"live": "쓰는 칼선", "draft": "작성", "confirmed": "확정", "all": "전체"},
            "chip": STATUS_CHIP,
            "md_rules": md_rules,
            "blank": dielines.blank_text,
            "dies": {dl.id: dielines.die(db, dl) for dl in rows},
            "layouts": {dl.id: len(dielines.layouts_of(db, dl)) for dl in rows},
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


# ================================================================ 칼선 작업


@router.get("/work")
def work(
    request: Request,
    db: DB,
    q: str | None = None,
    tab: str | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """칼선 작업 (목형실): 칼선 의뢰의 칼선마다 한 줄. 접수는 목록에서 바로, 작업·확정은 옆 패널."""
    require_perm(auth, perm.DESIGN_VIEW)
    all_rows = dept.dieline_rows(db, q)
    if tab not in dept.DL_TABS:  # 처음 열면 할 일부터: 새 의뢰가 있으면 새 의뢰
        tab = "new" if dept.dieline_tab_rows(all_rows, "new") else "working"
    rows = dept.dieline_tab_rows(all_rows, tab)
    return render(
        templates,
        request,
        "design/dieline_work.html",
        {
            "page_title": "칼선 작업",
            "rows": rows,
            "tab": tab,
            "tabs": dept.DL_TABS,
            "counts": dept.dieline_counts(all_rows),
            "q": q or "",
            "blank": dielines.blank_text,
            "can_accept": auth.can(WORK),
            "die_need": req_svc.rules.DIE_NEED,
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


# ================================================================ 칼선 하나


def _ri(db: DB, dl: Dieline, ri_id: int | None) -> tuple[DesignRequest | None, Any]:
    """화면을 연 칼선 의뢰 (?ri=). 없으면 이 칼선의 가장 최근 진행 중 의뢰."""
    ri = db.get(DesignRequestItem, ri_id) if ri_id else None
    if ri is not None and ri.dieline_id == dl.id:
        return db.get(DesignRequest, ri.request_id), ri
    for req in req_svc.die_requests_of_dieline(db, dl.id):
        if req.status not in ("stopped", "draft"):
            return req, next((x for x in req.items if x.dieline_id == dl.id), None)
    return None, None


@router.get("/{dieline_id}")
def detail(
    request: Request,
    dieline_id: int,
    db: DB,
    ri: int | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """칼선: 구성(제품·조)·칼사이즈·시트 크기를 넣고 [칼선 확정]. 기존 목형 연결, 목형 파일,
    이 칼선을 쓰는 판, 지난 버전. 목형 발주는 목형 작업에서."""
    require_perm(auth, perm.DESIGN_VIEW, perm.VIEW)
    dl = dielines.get(db, dieline_id)
    req, item = _ri(db, dl, ri)
    try:
        dielines.editable(db, dl)
        locked_why = None
    except BusinessError as e:
        locked_why = e.display()
    working = req is None or req.status in ("accepted", "working", "confirmed")
    can_work = auth.can(WORK) and working
    task = die.active_die(db, dieline_id=dl.id)
    asset = dielines.die(db, dl)
    lays = dielines.layouts_of(db, dl, live=False)
    versions = list(
        db.scalars(
            select(Dieline)
            .where(Dieline.customer_id == dl.customer_id, Dieline.serial == dl.serial)
            .order_by(Dieline.version.desc())
        )
    )
    back = f"/design/dielines/{dl.id}" + (f"?ri={item.id}" if item is not None else "")
    return render(
        templates,
        request,
        "design/dieline.html",
        {
            "page_title": f"{dl.name} 칼선",
            "dl": dl,
            "req": req,
            "ri": item,
            "back": back,
            "chip": STATUS_CHIP,
            "md_rules": md_rules,
            "blank": dielines.blank_text,
            "box_size": md.box_size_text,
            "locked_why": locked_why,
            "can_edit": can_work and locked_why is None,
            "can_header": auth.can(WORK),
            "can_confirm": can_work and dl.status == "draft",
            "missing": dielines.missing(dl),
            "can_accept": req is not None and req.status == "submitted" and auth.can(WORK),
            "can_version": auth.can(WORK) and dl.status != "stopped",
            "can_link": auth.can(prod_perm.DIE_ORDER) and task is None and dl.status != "stopped",
            "can_request_die": dl.status == "confirmed"
            and asset is None
            and dl.die_requested_at is None
            and task is None
            and auth.can_any(perm.REQUEST_EDIT, prod_perm.DIE_ORDER),
            "candidates": dielines.die_candidates(db, dl),
            "task": task,
            "asset": asset,
            "prep_status": prod_rules.PREP_STATUS,
            "layouts": lays,
            "versions": versions,
            "products": customer_products(db, dl.customer_id),
            "files": die_files.of_dieline(db, dl.id),
            "file_kinds": die_files.KIND,
            "can_files": auth.can_any(*FILES) and dl.status != "stopped",
            "max_mb": dfiles.max_bytes(db) // (1024 * 1024),
            "die_need": req_svc.rules.DIE_NEED,
        },
    )


def _ups(dl: Dieline, data: dict[str, Any]) -> dict[int, int]:
    out = {}
    for ln in dl.lines:
        raw = str(data.get(f"up_{ln.id}", "") or "").strip()
        if not raw:
            continue
        if not raw.isdigit():
            raise BusinessError(f"{ln.item.name}의 조는 1 이상의 정수로 넣어 주세요.")
        out[ln.id] = int(raw)
    return out


@router.post("/{dieline_id}")
def save(
    dieline_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """[저장] 한 번에: 이름·비고, 제품별 조, 칼사이즈·시트 크기."""
    require_perm(auth, WORK)
    dl = dielines.get(db, dieline_id)
    if "name" in data:
        dielines.update_header(db, dl, data.get("name"), data.get("note"))
    for line_id, up in _ups(dl, data).items():
        line = next(ln for ln in dl.lines if ln.id == line_id)
        if line.up != up:
            dielines.update_line(db, dl, line_id, up)
    if any(k in data for k in ("blank_length", "sheet_length")):
        dielines.update_sizes(
            db,
            dl,
            blank=(data.get("blank_length"), data.get("blank_width")),
            sheet=(data.get("sheet_length"), data.get("sheet_width")),
        )
    return _back(dl, data, "saved")


@router.post("/{dieline_id}/lines")
def add_line(
    dieline_id: int,
    db: DB,
    item: str = Form(""),
    up: str = Form("1"),
    back: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """제품 더하기 (합판)."""
    require_perm(auth, WORK)
    dl = dielines.get(db, dieline_id)
    it = db.scalar(select(Item).where(Item.code == item.strip())) if item.strip() else None
    if it is None:
        raise BusinessError("더할 제품을 골라 주세요.")
    dielines.add_line(db, dl, it.id, int(up) if up.strip().isdigit() else 1)
    return _back(dl, back, "saved")


@router.post("/{dieline_id}/lines/{line_id}/remove")
def remove_line(
    dieline_id: int,
    line_id: int,
    db: DB,
    back: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, WORK)
    dl = dielines.get(db, dieline_id)
    dielines.remove_line(db, dl, line_id)
    return _back(dl, back, "saved")


@router.post("/{dieline_id}/confirm")
def confirm(
    dieline_id: int, db: DB, back: str = Form(""), auth: AuthInfo = Depends(current_auth)
) -> Response:
    """칼선 확정 (목형 없어도). 작성 중인 판도 함께 확정되고 칼선 의뢰 단계가 오른다."""
    require_perm(auth, WORK)
    dl = dielines.get(db, dieline_id)
    dielines.confirm(db, dl)
    return _back(dl, back, "dieline_confirmed")


@router.post("/{dieline_id}/new-version")
def new_version(dieline_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    """칼선 새 버전 (작성): 잠긴 칼선·생산에 쓰인 칼선을 고칠 때. 판은 옮기지 않는다
    (판 새 버전을 만들면 그 판의 칼선도 새 버전이 된다)."""
    require_perm(auth, WORK)
    dl = dielines.get(db, dieline_id)
    new = dielines.new_version(db, dl)
    return flash_redirect(f"/design/dielines/{new.id}", "created")


@router.post("/{dieline_id}/die")
def link_die(
    dieline_id: int,
    db: DB,
    asset_id: str = Form(""),
    back: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """기존 목형 연결 (같은 고객 것이나 범용). 비우면 연결을 푼다. 그 칼선의 판 모두 같은 목형."""
    require_perm(auth, prod_perm.DIE_ORDER)
    dl = dielines.get(db, dieline_id)
    if asset_id.isdigit():
        die.link_existing(db, dl, int(asset_id))
        return _back(dl, back, "die_linked")
    dielines.link_die(db, dl, None)
    return _back(dl, back, "saved")


@router.post("/{dieline_id}/die-request")
def request_die(
    dieline_id: int, db: DB, back: str = Form(""), auth: AuthInfo = Depends(current_auth)
) -> Response:
    """목형 의뢰 → 목형 작업 「의뢰」. 수주 전환 때 저절로 생기기 전까지 (3단계) 버튼으로."""
    require_perm(auth, perm.REQUEST_EDIT, prod_perm.DIE_ORDER)
    dl = dielines.get(db, dieline_id)
    dielines.request_die(db, dl)
    return _back(dl, back, "die_requested")


@router.post("/{dieline_id}/files")
def upload(
    dieline_id: int,
    db: DB,
    kind: str = Form("layout"),
    note: str = Form(""),
    request_id: str = Form(""),
    back: str = Form(""),
    file: UploadFile | None = File(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """목형 파일 올리기. 영업은 고객 도면만 (칼선 의뢰 화면에서)."""
    if kind == "die_customer":
        require_perm(auth, *FILES, perm.REQUEST_EDIT)
    else:
        require_perm(auth, *FILES)
    dl = dielines.get(db, dieline_id)
    req = db.get(DesignRequest, int(request_id)) if request_id.isdigit() else None
    die_files.add(db, dl, kind, upload_file(db, file), note, request_id=req.id if req else None)
    return _back(dl, back, "file_uploaded")
