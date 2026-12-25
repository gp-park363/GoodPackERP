"""변경 승인 (12/18 프로세스 잠금, 12/25 게시판으로).

승인 요청(수량·납기·취소·구성품·보충 Job·외주·공정 조정)은 게시판 변경 요청 글에서 승인·반려한다
(routers/board.py). 여기는 예전 주소: 목록은 게시판으로 보내고, 승인·반려 POST는 그대로 받는다.
"""

from typing import Any

from fastapi import APIRouter, Depends, Form
from fastapi.responses import RedirectResponse, Response

from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.domain.production import changes
from app.domain.production import permissions as perm
from app.domain.sales import permissions as sales_perm
from app.web.erp.routers.masters import flash_redirect, require_perm
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB

router = APIRouter()

BASE = {"production": "/production/changes", "sales": "/sales/changes"}
VIEW = {"production": (perm.JOB_VIEW, perm.CHANGE_APPROVE), "sales": (sales_perm.VIEW,)}


# 12/25: 승인 요청은 게시판 변경 요청 글에서 승인·반려한다 (검토 「게시판·생산 오더 뒤 리비전」 Q2).
# 예전 목록 주소는 게시판의 내 부서 열린 변경 요청으로 보낸다
@router.get("/production/changes")
def production_changes(auth: AuthInfo = Depends(current_auth)) -> Response:
    require_perm(auth, *VIEW["production"])
    return RedirectResponse("/board?category=change&status=open", status_code=303)


@router.get("/sales/changes")
def sales_changes(auth: AuthInfo = Depends(current_auth)) -> Response:
    require_perm(auth, *VIEW["sales"])
    return RedirectResponse("/board?category=change&status=open", status_code=303)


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
    cr = _get(db, side, req_id, auth)
    changes.approve(db, cr, note)
    return flash_redirect(changes.board_link(cr), "change_approved")


@router.post("/{side}/changes/{req_id}/reject")
def reject(
    side: str, req_id: int, db: DB, note: str = Form(""), auth: AuthInfo = Depends(current_auth)
) -> Response:
    if side not in BASE:
        raise NotFoundError("페이지를 찾을 수 없어요.")
    cr = _get(db, side, req_id, auth)
    changes.reject(db, cr, note)
    return flash_redirect(changes.board_link(cr), "change_rejected")
