"""디자인 › 목형 › 목형 파일 (12/25 목형 메뉴 정리): 고객 도면·판배열 파일·칼선 도면·기타를
칼선마다 (12/29) 모아 찾고 받는다. 목형실이 칼선 화면이나 이 메뉴에서 칼선을 골라 올린다."""

from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import select

from app.core import files
from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import permissions as md_perm
from app.domain.masterdata.models import Dieline, Layout
from app.domain.production import permissions as prod_perm
from app.domain.sales import design_files as dfiles
from app.domain.sales import die_files
from app.domain.sales import permissions as perm
from app.domain.sales.models import DesignRequest
from app.web.erp.routers.masters import flash_redirect, require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter()

VIEW = (perm.DESIGN_VIEW,)
# 받기: 디자인 메뉴 + 목형 발주(칼선 도면)·Job 보기(판배열)
GET = (perm.DESIGN_VIEW, prod_perm.DIE_ORDER, prod_perm.JOB_VIEW)
EDIT = md_perm.LAYOUT_EDIT  # 목형실 (판 구성 수정)


def _safe(back: str, default: str) -> str:
    return back if back.startswith("/") and not back.startswith("//") else default


def upload_file(db: DB, file: UploadFile | None) -> files.FileObject:
    if file is None or not file.filename:
        raise BusinessError("파일을 골라 주세요.")
    return die_files.store(db, file.file, file.filename, file.content_type)


@router.get("/design/die-files")
def file_list(
    request: Request,
    db: DB,
    q: str | None = None,
    kind: str | None = None,
    view: str = "current",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, *VIEW)
    kind = kind if kind in die_files.KIND else ""
    rows = die_files.rows(db, q=q, kind=kind or None, with_old=view == "all")
    can_upload = auth.can(EDIT)
    plates = (
        db.execute(
            select(Dieline.code, Dieline.name)
            .where(Dieline.status != "stopped", Dieline.is_active.is_(True))
            .order_by(Dieline.id.desc())
            .limit(500)
        ).all()
        if can_upload
        else []
    )
    return render(
        templates,
        request,
        "design/die_files.html",
        {
            "page_title": "목형 파일",
            "rows": rows,
            "q": q or "",
            "kind": kind,
            "view": view,
            "kinds": die_files.KIND,
            "plate_choices": [(c, f"{n} {c}") for c, n in plates],
            "can_upload": can_upload,
            "max_mb": dfiles.max_bytes(db) // (1024 * 1024),
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


@router.post("/design/die-files")
def file_upload(
    db: DB,
    plate: str = Form(""),
    kind: str = Form("layout"),
    note: str = Form(""),
    file: UploadFile | None = File(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """목형 파일 메뉴에서 올리기: 칼선(코드)을 골라서."""
    require_perm(auth, EDIT)
    dl = db.scalar(select(Dieline).where(Dieline.code == plate.strip()))
    if dl is None:
        raise BusinessError("파일을 붙일 칼선을 골라 주세요.")
    die_files.add(db, dl, kind, upload_file(db, file), note)
    return flash_redirect(f"/design/die-files?q={quote(dl.code)}", "file_uploaded")


@router.post("/design/layouts/{layout_id}/files")
def layout_upload(
    layout_id: int,
    db: DB,
    kind: str = Form("layout"),
    note: str = Form(""),
    request_id: str = Form(""),
    back: str = Form(""),
    file: UploadFile | None = File(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """목형 작업 화면(판)에서 올리기. 목형 의뢰 판이면 의뢰도 남긴다 (어디서 왔는지)."""
    require_perm(auth, EDIT)
    lay = db.get(Layout, layout_id)
    if lay is None:
        raise NotFoundError("판을 찾을 수 없어요.")
    req = db.get(DesignRequest, int(request_id)) if request_id.isdigit() else None
    die_files.add(db, lay, kind, upload_file(db, file), note, request_id=req.id if req else None)
    return flash_redirect(_safe(back, f"/design/die-files?q={quote(lay.code)}"), "file_uploaded")


@router.get("/design/die-files/{file_row_id}/download")
def download(file_row_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    f = die_files.get(db, file_row_id)
    require_perm(auth, *GET)
    obj, fh = files.open_for_download(
        db, f.file_id, purpose=f"{die_files.KIND[f.kind]} {f.file.original_name}"
    )
    return StreamingResponse(
        fh,
        media_type=obj.content_type or "application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(obj.original_name)}"},
    )


@router.post("/design/die-files/{file_row_id}/retire")
def retire(
    file_row_id: int,
    db: DB,
    back: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """지난 파일로 돌리기 (지우지 않는다)."""
    require_perm(auth, EDIT)
    die_files.retire(db, die_files.get(db, file_row_id))
    return flash_redirect(_safe(back, "/design/die-files"), "file_retired")
