"""생산 변경 승인 (12/18 프로세스 잠금): 생산 확정 뒤 영업의 수량 변경·라인 취소·공정 변경 요청.

생산관리 중 권한자(추가 역할 production_change)가 Job·발주를 보고 승인하면 바로 반영한다.
"""

from typing import Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import Response
from sqlalchemy import select

from app.core.auth.models import AppUser
from app.core.auth.service import AuthInfo
from app.domain.production import changes
from app.domain.production import permissions as perm
from app.web.erp.routers.masters import flash_redirect, require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/production/changes")


@router.get("")
def change_list(
    request: Request, db: DB, status: str = "pending", auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.JOB_VIEW, perm.CHANGE_APPROVE)
    status = status if status in changes.STATUS or status == "all" else "pending"
    rows = changes.listing(db, None if status == "all" else status)
    ids = {u for r in rows for u in (r.created_by, r.decided_by) if u}
    users = dict(db.execute(select(AppUser.id, AppUser.name).where(AppUser.id.in_(ids))).all())
    ctx: dict[str, Any] = {
        "page_title": "변경 승인",
        "rows": rows,
        "status": status,
        "statuses": changes.STATUS,
        "kinds": changes.KIND,
        "chips": changes.STATUS_CHIP,
        "users": users,
        "pending_count": len(changes.pending(db)),
        "can_approve": auth.can(perm.CHANGE_APPROVE),
    }
    return render(templates, request, "production/changes.html", ctx)


@router.post("/{req_id}/approve")
def approve(
    req_id: int, db: DB, note: str = Form(""), auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.CHANGE_APPROVE)
    changes.approve(db, changes.get(db, req_id), note)
    return flash_redirect("/production/changes", "change_approved")


@router.post("/{req_id}/reject")
def reject(
    req_id: int, db: DB, note: str = Form(""), auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.CHANGE_APPROVE)
    changes.reject(db, changes.get(db, req_id), note)
    return flash_redirect("/production/changes", "change_rejected")
