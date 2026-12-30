"""목형 › 칼선 작업 · 칼선 대장 (12/29 흐름 개편 1단계, 12/29 회의, 개발 현황 14.3.2).

칼선 = 견적 하나에 하나: 박스(견적의 박스, 박스마다 칼선 도면) + 판배열 여러 개
(앉힌 박스·조, 시트 규격, 칼사이즈 하나·기준 원지/원단, 합판 도면, 목형).
영업이 견적에서 칼선 의뢰 → 목형실 접수 → 작업 → 칼선 확정 (목형 없어도). 칼선 대장에 남는다.
기존 목형 연결은 칼선 화면(판배열마다)에서, 목형 제작(발주·입고)은 목형 작업에서.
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
from app.domain.masterdata.models import DielineSet
from app.domain.production import die
from app.domain.production import permissions as prod_perm
from app.domain.production import rules as prod_rules
from app.domain.sales import design_dept as dept
from app.domain.sales import design_files as dfiles
from app.domain.sales import die_files
from app.domain.sales import permissions as perm
from app.domain.sales import request as req_svc
from app.domain.sales.models import DesignRequest, DesignRequestItem
from app.web.erp.routers.die_files import upload_file
from app.web.erp.routers.masters import flash_redirect, require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/design/dielines")

WORK = perm.DIE_REQUEST_ACCEPT  # 목형실: 칼선 의뢰 접수·작업·확정
FILES = (md_perm.LAYOUT_EDIT, perm.DIE_REQUEST_ACCEPT)
STATUS_CHIP = {"draft": "orange", "confirmed": "green", "stopped": "grey"}


def _safe(back: str, default: str) -> str:
    return back if back.startswith("/") and not back.startswith("//") else default


# ================================================================ 칼선 대장


@router.get("")
def register(
    request: Request,
    db: DB,
    q: str | None = None,
    status: str = "live",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """칼선 대장: 고객·박스(제품)·코드·견적으로 찾기. 지난 버전·중지도 볼 수 있다."""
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
            "statuses": {
                "live": "쓰는 칼선",
                "draft": "작성",
                "confirmed": "확정",
                "all": "전체 (지난 버전·중지)",
            },
            "chip": STATUS_CHIP,
            "md_rules": md_rules,
            "dl": dielines,
            "layouts": {ds.id: len(dielines.set_layouts(db, ds)) for ds in rows},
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
            "dl_mod": dielines,
            "can_accept": auth.can(WORK),
            "die_need": req_svc.rules.DIE_NEED,
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


# ================================================================ 칼선 하나


def _back(ds: DielineSet, data: dict[str, Any] | str, key: str) -> Response:
    raw = data.get("back", "") if isinstance(data, dict) else data
    return flash_redirect(_safe(str(raw or ""), f"/design/dielines/{ds.id}"), key)


def _ri(db: DB, ds: DielineSet, ri_id: int | None) -> tuple[DesignRequest | None, Any]:
    """화면을 연 칼선 의뢰 (?ri=). 없으면 이 칼선의 가장 최근 진행 중 의뢰."""
    ri = db.get(DesignRequestItem, ri_id) if ri_id else None
    if ri is not None and ri.dieline_set_id == ds.id:
        return db.get(DesignRequest, ri.request_id), ri
    for req in req_svc.die_requests_of_set(db, ds.id):
        if req.status not in ("stopped", "draft"):
            return req, next((x for x in req.items if x.dieline_set_id == ds.id), None)
    return None, None


def _locked(db: DB, dl: Any) -> str | None:
    try:
        dielines.editable(db, dl)
        return None
    except BusinessError as e:
        return e.display()


@router.get("/{set_id}")
def detail(
    request: Request,
    set_id: int,
    db: DB,
    ri: int | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """칼선: 칼선 안(구성 조·칼사이즈·파일 하나)을 여러 개 써 보고 하나로 [이 안으로 확정] (12/30).
    목형 파일, 판배열을 쓰는 판, 지난 버전. 목형 발주는 목형 작업에서."""
    require_perm(auth, perm.DESIGN_VIEW, perm.VIEW)
    ds = dielines.get_set(db, set_id)
    req, item = _ri(db, ds, ri)
    working = req is None or req.status in ("accepted", "working", "confirmed")
    can_work = auth.can(WORK) and working and ds.status != "stopped"
    dls = dielines.live(ds)
    files = die_files.of_set(db, ds.id)
    versions = list(
        db.scalars(
            select(DielineSet)
            .where(DielineSet.customer_id == ds.customer_id, DielineSet.serial == ds.serial)
            .order_by(DielineSet.version.desc())
        )
    )
    tasks = {dl.id: die.active_die(db, dieline_id=dl.id) for dl in dls}
    assets = {dl.id: dielines.die(db, dl) for dl in dls}
    can_die = auth.can(prod_perm.DIE_ORDER)
    back = f"/design/dielines/{ds.id}" + (f"?ri={item.id}" if item is not None else "")
    return render(
        templates,
        request,
        "design/dieline.html",
        {
            "page_title": f"{ds.name} 칼선",
            "ds": ds,
            "dls": dls,
            "req": req,
            "ri": item,
            "back": back,
            "chip": STATUS_CHIP,
            "md_rules": md_rules,
            "dl": dielines,
            "box_size": md.box_size_text,
            "locked": {d.id: _locked(db, d) for d in dls},
            "missing": {d.id: dielines.option_missing(d) for d in dls},
            "set_missing": dielines.set_missing(ds),
            "can_work": can_work,
            "can_header": auth.can(WORK),
            "can_confirm": can_work and ds.status == "draft",
            "can_accept": req is not None and req.status == "submitted" and auth.can(WORK),
            "can_version": auth.can(WORK)
            and ds.status == "confirmed"
            and all(v.version <= ds.version for v in versions),
            "can_link": {
                d.id: can_die and tasks[d.id] is None and d.status != "stopped" for d in dls
            },
            "can_request_die": {
                d.id: d.status == "confirmed"
                and assets[d.id] is None
                and d.die_requested_at is None
                and tasks[d.id] is None
                and auth.can_any(perm.REQUEST_EDIT, prod_perm.DIE_ORDER)
                for d in dls
            },
            "candidates": {d.id: dielines.die_candidates(db, d) for d in dls},
            "tasks": tasks,
            "assets": assets,
            "prep_status": prod_rules.PREP_STATUS,
            "layouts": {d.id: dielines.layouts_of(db, d, live=False) for d in dls},
            "versions": versions,
            "files": files,
            "box_files": {b.id: [f for f in files if f.dieline_box_id == b.id] for b in ds.boxes},
            "dl_files": {d.id: [f for f in files if f.dieline_id == d.id] for d in dls},
            "file_kinds": die_files.KIND,
            "can_files": auth.can_any(*FILES) and ds.status != "stopped",
            "max_mb": dfiles.max_bytes(db) // (1024 * 1024),
        },
    )


def _dieline_values(dl_id: int, item_ids: list[int], data: dict[str, Any]) -> dict[str, Any]:
    """판배열 칸: d{id}_name … d{id}_up_{item}. 막힌 칸(disabled)은 오지 않는다."""
    p = f"d{dl_id}_"
    out = {k[len(p) :]: v for k, v in data.items() if k.startswith(p) and "_up_" not in k}
    if any(k.startswith(f"{p}up_") for k in data):
        out["ups"] = {i: data.get(f"{p}up_{i}", "") for i in item_ids}
    return out


@router.post("/{set_id}")
async def save(
    request: Request, set_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """[저장] 한 번에: 칼선 이름·비고, 안마다 이름·구성 조·칼사이즈·의견, 안의 칼선 파일
    (d{id}_file, 안마다 하나 — 새로 올리면 앞 파일은 지난 파일, 12/30)."""
    require_perm(auth, WORK)
    form = await request.form()
    data: dict[str, Any] = {k: v for k, v in form.multi_items() if not hasattr(v, "read")}
    ds = dielines.get_set(db, set_id)
    if "name" in data:
        dielines.update_header(db, ds, data.get("name"), data.get("note"))
    items = [b.item_id for b in ds.boxes]
    for dl in dielines.live(ds):
        if values := _dieline_values(dl.id, items, data):
            dielines.update_dieline(db, dl, values)
        up = form.get(f"d{dl.id}_file")
        if up is not None and hasattr(up, "read") and getattr(up, "filename", ""):
            dielines.editable(db, dl)
            die_files.add(db, dl, "layout", upload_file(db, up))  # type: ignore[arg-type]
    return _back(ds, data, "saved")


@router.post("/{set_id}/confirm")
def confirm(
    set_id: int,
    db: DB,
    dieline_id: str = Form(""),
    back: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """칼선 확정 = 고른 안 하나로 (12/30, 목형 없어도). 다른 작성 중인 안은 빠지고,
    작성 중인 판도 함께 확정, 의뢰 단계가 오른다."""
    require_perm(auth, WORK)
    ds = dielines.get_set(db, set_id)
    dl = _dl(db, ds, int(dieline_id)) if dieline_id.isdigit() else None
    dielines.confirm_set(db, ds, dl)
    return _back(ds, back, "dieline_confirmed")


@router.post("/{set_id}/new-version")
def new_version(set_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    """칼선 새 버전 (작성): 잠긴 판배열·생산에 쓰인 판배열을 고칠 때. 판은 옮기지 않는다
    (판 새 버전을 만들면 그 판의 칼선도 새 버전이 된다)."""
    require_perm(auth, WORK)
    ds = dielines.get_set(db, set_id)
    new, _ = dielines.new_version(db, ds)
    return flash_redirect(f"/design/dielines/{new.id}", "created")


@router.post("/{set_id}/dielines")
def add_dieline(
    set_id: int, db: DB, back: str = Form(""), auth: AuthInfo = Depends(current_auth)
) -> Response:
    """칼선 안 더하기 (A+B 합판, A 독판 …)."""
    require_perm(auth, WORK)
    ds = dielines.get_set(db, set_id)
    dl = dielines.add_dieline(db, ds)
    return flash_redirect(f"/design/dielines/{ds.id}#dl-{dl.id}", "created")


def _dl(db: DB, ds: DielineSet, dieline_id: int) -> Any:
    dl = dielines.get(db, dieline_id)
    if dl.set_id != ds.id:
        raise BusinessError("이 칼선의 칼선 안이 아니에요.")
    return dl


@router.post("/{set_id}/dielines/{dieline_id}/stop")
def stop_dieline(
    set_id: int,
    dieline_id: int,
    db: DB,
    back: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """칼선 안 빼기 (판·목형이 없을 때)."""
    require_perm(auth, WORK)
    ds = dielines.get_set(db, set_id)
    dielines.stop_dieline(db, _dl(db, ds, dieline_id))
    return _back(ds, back, "saved")


@router.post("/{set_id}/dielines/{dieline_id}/die")
def link_die(
    set_id: int,
    dieline_id: int,
    db: DB,
    asset_id: str = Form(""),
    back: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """기존 목형 연결 (같은 고객 것이나 범용). 비우면 연결을 푼다. 그 판배열의 판 모두 같은 목형."""
    require_perm(auth, prod_perm.DIE_ORDER)
    ds = dielines.get_set(db, set_id)
    dl = _dl(db, ds, dieline_id)
    if asset_id.isdigit():
        die.link_existing(db, dl, int(asset_id))
        return _back(ds, back, "die_linked")
    dielines.link_die(db, dl, None)
    return _back(ds, back, "saved")


@router.post("/{set_id}/dielines/{dieline_id}/die-request")
def request_die(
    set_id: int,
    dieline_id: int,
    db: DB,
    back: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """목형 의뢰 → 목형 작업 「의뢰」. 고객 발주 전환 때 저절로 생기기 전까지 (3단계) 버튼으로."""
    require_perm(auth, perm.REQUEST_EDIT, prod_perm.DIE_ORDER)
    ds = dielines.get_set(db, set_id)
    dielines.request_die(db, _dl(db, ds, dieline_id))
    return _back(ds, back, "die_requested")


@router.post("/{set_id}/files")
def upload(
    set_id: int,
    db: DB,
    kind: str = Form("cutline"),
    target: str = Form(""),
    note: str = Form(""),
    request_id: str = Form(""),
    back: str = Form(""),
    file: UploadFile | None = File(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """목형 파일 올리기. target = 「b{박스 줄}」(박스 칼선 도면) · 「d{판배열}」(합판 도면 등) ·
    비움(칼선 공통: 고객 도면·기타). 영업은 고객 도면만 (칼선 의뢰 화면에서)."""
    if kind == "die_customer":
        require_perm(auth, *FILES, perm.REQUEST_EDIT)
    else:
        require_perm(auth, *FILES)
    ds = dielines.get_set(db, set_id)
    req = db.get(DesignRequest, int(request_id)) if request_id.isdigit() else None
    obj = upload_file(db, file)
    rid = req.id if req else None
    if target.startswith("d") and target[1:].isdigit():
        die_files.add(db, _dl(db, ds, int(target[1:])), kind, obj, note, request_id=rid)
    elif target.startswith("b") and target[1:].isdigit():
        die_files.add(db, ds, kind, obj, note, request_id=rid, box_id=int(target[1:]))
    else:
        die_files.add(db, ds, kind, obj, note, request_id=rid)
    return _back(ds, back, "file_uploaded")
