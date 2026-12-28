"""디자인 › 디자인 파일 (12/25 디자인 메뉴 정리): 고객 파일·디자인 파일·후가공 금형 파일·기타와
시안·컨펌본을 한곳에서 찾고 받는다. 고객 파일은 영업이 의뢰에, 나머지는 디자인실이 디자인 작업에
올린다 (이 메뉴에서도 디자인 작업을 골라 올린다)."""

from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import select

from app.core import files
from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError
from app.domain.masterdata.models import Item
from app.domain.production import permissions as prod_perm
from app.domain.sales import design_files as dfiles
from app.domain.sales import permissions as perm
from app.domain.sales.models import Design, DesignFile, DesignRequest
from app.web.erp.routers.designs import require_work
from app.web.erp.routers.masters import flash_redirect, require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter()

# 받기: 디자인 메뉴를 보는 사람 + 고객 파일은 의뢰 작성(영업), 후가공 금형 파일은 박·수지판 발주
VIEW = (perm.DESIGN_VIEW, perm.DESIGN_CONFIRM)
GET_EXTRA = {
    "customer": (perm.REQUEST_EDIT,),
    "tooling": (prod_perm.FOIL_ORDER, prod_perm.RESIN_ORDER),
}


def can_get(auth: AuthInfo, kind: str) -> bool:
    return any(auth.can(p) for p in (*VIEW, *GET_EXTRA.get(kind, ())))


def upload_file(db: DB, file: UploadFile | None) -> files.FileObject:
    if file is None or not file.filename:
        raise BusinessError("파일을 골라 주세요.")
    return dfiles.store(db, file.file, file.filename, file.content_type)


@router.get("/design/files")
def file_list(
    request: Request,
    db: DB,
    q: str | None = None,
    kind: str | None = None,
    view: str = "current",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, *VIEW)
    kind = kind if kind in dfiles.SHOWN_KIND else ""
    rows = dfiles.rows(db, q=q, kind=kind or None, with_old=view == "all")
    can_upload = auth.can(perm.DESIGN_EDIT)
    designs = (
        db.execute(
            select(Design.code, Item.name)
            .join(Item, Item.id == Design.item_id)
            .where(Design.status != "stopped")
            .order_by(Design.id.desc())
            .limit(500)
        ).all()
        if can_upload
        else []
    )
    return render(
        templates,
        request,
        "design/files.html",
        {
            "page_title": "디자인 파일",
            "rows": rows,
            "q": q or "",
            "kind": kind,
            "view": view,
            "kinds": dfiles.SHOWN_KIND,
            "upload_kinds": {k: dfiles.KIND[k] for k in dfiles.DESIGN_KINDS},
            "design_choices": [(c, f"{n} {c}") for c, n in designs],
            "can_upload": can_upload,
            "can_retire": auth.can(perm.DESIGN_EDIT),
            "max_mb": dfiles.max_bytes(db) // (1024 * 1024),
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


@router.post("/design/files")
def file_upload(
    db: DB,
    design: str = Form(""),
    kind: str = Form("design"),
    note: str = Form(""),
    file: UploadFile | None = File(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """디자인 파일 메뉴에서 올리기: 디자인 작업(번호)을 골라서."""
    require_perm(auth, perm.DESIGN_EDIT)
    d = db.scalar(select(Design).where(Design.code == design.strip()))
    if d is None:
        raise BusinessError("파일을 붙일 디자인 작업을 골라 주세요.")
    dfiles.add_design_file(db, d, kind, upload_file(db, file), note)
    return flash_redirect(f"/design/files?q={quote(d.code)}", "file_uploaded")


@router.post("/sales/designs/{design_id}/files")
def design_upload(
    design_id: int,
    db: DB,
    kind: str = Form("design"),
    note: str = Form(""),
    file: UploadFile | None = File(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """디자인 작업 화면의 파일 카드에서 올리기."""
    d = db.get(Design, design_id)
    if d is None:
        raise BusinessError("디자인을 찾을 수 없어요.")
    require_work(db, d, auth)  # 담당자·디자인리더 (12/28)
    dfiles.add_design_file(db, d, kind, upload_file(db, file), note)
    return flash_redirect(f"/sales/designs/{design_id}", "file_uploaded")


@router.post("/sales/requests/{request_id}/files")
def request_upload(
    request_id: int,
    db: DB,
    note: str = Form(""),
    file: UploadFile | None = File(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """영업이 디자인 의뢰를 쓸 때 고객 파일을 첨부한다."""
    require_perm(auth, perm.REQUEST_EDIT)
    req = db.get(DesignRequest, request_id)
    if req is None:
        raise BusinessError("의뢰를 찾을 수 없어요.")
    dfiles.add_customer_file(db, req, upload_file(db, file), note)
    return flash_redirect(f"/sales/requests/{request_id}", "file_uploaded")


@router.get("/design/files/{file_row_id}/download")
def download(file_row_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    f = dfiles.get(db, file_row_id)
    if not can_get(auth, f.kind):
        require_perm(auth, *VIEW)  # 권한 없음 응답
    obj, fh = files.open_for_download(
        db, f.file_id, purpose=f"{dfiles.KIND[f.kind]} {f.file.original_name}"
    )
    return StreamingResponse(
        fh,
        media_type=obj.content_type or "application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(obj.original_name)}"},
    )


@router.post("/design/files/{file_row_id}/retire")
def retire(
    file_row_id: int,
    db: DB,
    back: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """지난 파일로 돌리기 (지우지 않는다). 고객 파일은 의뢰를 쓰는 영업, 나머지는 디자인."""
    f: DesignFile = dfiles.get(db, file_row_id)
    require_perm(auth, perm.REQUEST_EDIT if f.kind == "customer" else perm.DESIGN_EDIT)
    if f.kind != "customer" and f.design_id and (d := db.get(Design, f.design_id)):
        require_work(db, d, auth)  # 디자인 파일은 그 작업의 담당자·디자인리더 (12/28)
    dfiles.retire(db, f)
    target = back if back.startswith("/") and not back.startswith("//") else "/design/files"
    return flash_redirect(target, "file_retired")
