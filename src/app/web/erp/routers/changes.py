"""변경 승인 (12/18 프로세스 잠금).

- 생산관리 › 변경 승인: 생산 확정 뒤 영업의 수량·납기 변경·라인 취소 요청.
  생산관리 중 권한자(추가 역할 production_change)가 Job·발주를 보고 승인하면 바로 반영한다.
- 영업 › 공정 조정 승인: 생산관리의 공정 조정(사내/외주·외주처·세부 공정·순서) 요청을 영업이 승인.
"""

from typing import Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import Response
from sqlalchemy import select

from app.core.auth.models import AppUser
from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.domain.production import changes
from app.domain.production import permissions as perm
from app.domain.sales import permissions as sales_perm
from app.web.erp.routers.masters import flash_redirect, require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter()

BASE = {"production": "/production/changes", "sales": "/sales/changes"}
VIEW = {"production": (perm.JOB_VIEW, perm.CHANGE_APPROVE), "sales": (sales_perm.VIEW,)}
DESC = {
    "production": "생산 확정 뒤 영업의 수량·납기 변경, 라인 취소 요청이에요. "
    "Job 투입 시트·발주를 보고 승인하면 바로 반영되고, 반려하면 사유가 영업에 가요.",
    "sales": "생산관리의 공정 조정(사내/외주·외주처·세부 공정·순서) 요청이에요. "
    "품목을 등록한 영업이 승인해요. 승인하면 품목 공정에 반영되고 다음 오더부터 적용돼요. "
    "외주 변경(생산 확정된 Job의 외주 공정을 자체로 돌리거나 업체 변경)은 수주 담당 영업이 "
    "승인하고, 승인하면 지금 외주 발주를 취소하고 바로 반영돼요. 반려하면 사유가 생산관리에 가요.",
}


def _list(request: Request, db: DB, side: str, status: str, auth: AuthInfo) -> Response:
    require_perm(auth, *VIEW[side])
    status = status if status in changes.STATUS or status == "all" else "pending"
    rows = changes.listing(db, side, None if status == "all" else status)
    ids = {u for r in rows for u in (r.created_by, r.decided_by) if u}
    users = dict(db.execute(select(AppUser.id, AppUser.name).where(AppUser.id.in_(ids))).all())
    ctx: dict[str, Any] = {
        "page_title": "변경 승인" if side == "production" else "공정 조정 승인",
        "base": BASE[side],
        "desc": DESC[side],
        "rows": rows,
        "status": status,
        "statuses": changes.STATUS,
        "kinds": changes.KIND,
        "chips": changes.STATUS_CHIP,
        "users": users,
        "pending_count": len(changes.pending(db, side=side)),
        "can_approve": auth.can(changes.SIDE_PERM[side]),
        # 줄마다 승인할 수 있는지 (공정 조정 = 품목을 등록한 영업만)
        "mine": {
            r.id
            for r in rows
            if r.status == "pending" and changes.may_decide(db, r, auth.user_id, auth.permissions)
        },
        "owners": {r.id: changes.deciders(db, r) for r in rows if r.status == "pending"},
    }
    ids |= {u for v in ctx["owners"].values() for u in v}
    ctx["users"] = dict(
        db.execute(select(AppUser.id, AppUser.name).where(AppUser.id.in_(ids))).all()
    )
    return render(templates, request, "production/changes.html", ctx)


@router.get("/production/changes")
def production_changes(
    request: Request, db: DB, status: str = "pending", auth: AuthInfo = Depends(current_auth)
) -> Response:
    return _list(request, db, "production", status, auth)


@router.get("/sales/changes")
def sales_changes(
    request: Request, db: DB, status: str = "pending", auth: AuthInfo = Depends(current_auth)
) -> Response:
    return _list(request, db, "sales", status, auth)


def _get(db: DB, side: str, req_id: int, auth: AuthInfo) -> Any:
    cr = changes.get(db, req_id)
    if changes.side_of(cr) != side:
        raise NotFoundError("변경 요청을 찾을 수 없어요.")
    require_perm(auth, changes.approver_perm(cr))
    if not changes.may_decide(db, cr, auth.user_id, auth.permissions):
        raise BusinessError(
            "이 요청은 다른 담당자가 승인해요.", "공정 조정은 품목을 등록한 영업이 승인해요."
        )
    return cr


@router.post("/{side}/changes/{req_id}/approve")
def approve(
    side: str, req_id: int, db: DB, note: str = Form(""), auth: AuthInfo = Depends(current_auth)
) -> Response:
    if side not in BASE:
        raise NotFoundError("페이지를 찾을 수 없어요.")
    changes.approve(db, _get(db, side, req_id, auth), note)
    return flash_redirect(BASE[side], "change_approved")


@router.post("/{side}/changes/{req_id}/reject")
def reject(
    side: str, req_id: int, db: DB, note: str = Form(""), auth: AuthInfo = Depends(current_auth)
) -> Response:
    if side not in BASE:
        raise NotFoundError("페이지를 찾을 수 없어요.")
    changes.reject(db, _get(db, side, req_id, auth), note)
    return flash_redirect(BASE[side], "change_rejected")


