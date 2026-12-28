"""진행 기록 공통 화면 (12/15): 어느 문서든 '시간·작성자·내용·파일' 한 줄 쓰기와 파일 받기.

문서를 볼 수 있는 사람은 기록도 남길 수 있다 (부서 사이 진행 공유가 목적).
12/28: 사람이 쓰는 기록은 게시판 「진행」 글로(사내 누구나). 여기 남는 것은 상태 변경·컨펌처럼
저절로 남는 기록과 그 전에 쓴 파일 받기뿐이다.
"""

from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, UploadFile
from fastapi.responses import RedirectResponse, Response, StreamingResponse
from sqlalchemy.orm import Session

from app.core import activity, files
from app.core.auth.service import AuthInfo, ForbiddenError
from app.core.errors import NotFoundError
from app.domain.material import permissions as po_perm
from app.domain.material.models import PurchaseOrder
from app.domain.mes import permissions as os_perm
from app.domain.mes.models import OutsourceOrder
from app.domain.production import permissions as job_perm
from app.domain.production.models import Job
from app.domain.sales import permissions as sales_perm
from app.domain.sales.models import Design, DesignRequest, Quote, SalesOrder
from app.domain.shipping import permissions as ship_perm
from app.domain.shipping.models import Shipment
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB

router = APIRouter(prefix="/activity")


@dataclass(frozen=True)
class Target:
    model: Any
    perms: tuple[str, ...]  # 하나라도 있으면 보기·쓰기
    url: str  # 문서 화면 ({id})


TARGETS: dict[str, Target] = {
    "quote": Target(Quote, (sales_perm.VIEW, sales_perm.DESIGN_VIEW), "/sales/quotes/{id}"),
    "design_request": Target(DesignRequest, (sales_perm.DESIGN_VIEW,), "/sales/requests/{id}"),
    "design": Target(
        Design, (sales_perm.DESIGN_VIEW, sales_perm.DESIGN_CONFIRM), "/sales/designs/{id}"
    ),  # 컨펌 기록하는 영업도 (12/28, 상세 화면과 같게)
    "sales_order": Target(
        SalesOrder, (sales_perm.VIEW, sales_perm.DESIGN_VIEW), "/sales/orders/{id}?tab=activity"
    ),
    "job": Target(Job, (job_perm.JOB_VIEW,), "/production/jobs/{id}"),
    "purchase_order": Target(
        PurchaseOrder,
        (po_perm.VIEW, po_perm.SHEET_ORDER, po_perm.SHEET_VIEW, po_perm.SUB_VIEW),
        "/purchase/orders/{id}",
    ),
    "outsource_order": Target(OutsourceOrder, (os_perm.OS_VIEW,), "/outsource/orders/{id}"),
    "shipment": Target(Shipment, (ship_perm.VIEW,), "/shipping/shipments/{id}"),
}


def _target(db: Session, auth: AuthInfo, entity: str, entity_id: int) -> tuple[Target, Any]:
    t = TARGETS.get(entity)
    if t is None:
        raise NotFoundError("진행 기록을 남길 수 없는 문서예요.")
    if not any(auth.can(p) for p in t.perms):
        raise ForbiddenError()
    obj = db.get(t.model, entity_id)
    if obj is None:
        raise NotFoundError("없는 문서예요.")
    return t, obj


@router.post("/{entity}/{entity_id}")
def add_log(
    entity: str,
    entity_id: int,
    db: DB,
    content: str = Form(""),
    next: str = Form(""),
    file: UploadFile | None = File(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    t, obj = _target(db, auth, entity, entity_id)
    # 12/28 통합: 사람이 쓰는 기록은 게시판 「진행」 글로 (기록 탭은 저절로 남는 것만)
    from app.domain.board import service as board

    uploads = [(file.file, file.filename, file.content_type)] if file and file.filename else []
    board.quick_post(db, entity, obj.id, content, uploads=uploads)
    url = next if next.startswith("/") and not next.startswith("//") else t.url.format(id=obj.id)
    url = url.split("#")[0]
    sep = "&" if "?" in url else "?"
    return RedirectResponse(f"{url}{sep}msg=board_posted#board", status_code=303)


def _upload(db: Session, file: UploadFile | None, entity: str) -> files.FileObject | None:
    if file is None or not file.filename:
        return None
    return files.store(db, file.file, file.filename, entity, file.content_type)


@router.get("/files/{log_id}")
def download(log_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    log = db.get(activity.ActivityLog, log_id)
    if log is None or log.file_id is None:
        raise NotFoundError("진행 기록 파일이 없어요.")
    _target(db, auth, log.entity, log.entity_id)
    obj, fh = files.open_for_download(db, log.file_id, purpose=f"진행 기록 {log.entity}")
    return StreamingResponse(
        fh,
        media_type=obj.content_type or "application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(obj.original_name)}"},
    )
