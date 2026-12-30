"""생산 확정 실행 기록 (변경 검토 3.2): 실행마다 확정 n건, 미통과 n건과 이유.
실행은 생산 › 생산 오더 [확인] (12/31, 4-2). 메뉴에는 없고 발주서 확정 검증 탭에서 연다."""

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from app.core.auth.service import AuthInfo
from app.core.errors import NotFoundError
from app.domain.sales import permissions as perm
from app.domain.sales import release
from app.domain.sales.models import ReleaseRun
from app.web.erp.routers.masters import require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/sales/release")


def _page(request: Request, db: DB, run: ReleaseRun | None) -> Response:
    runs = release.recent_runs(db)
    run = run or (runs[0] if runs else None)
    ctx: dict[str, Any] = {
        "page_title": "생산 확정",
        "runs": runs,
        "run": run,
        "state": release.STATE,
    }
    return render(templates, request, "sales/release/list.html", ctx)


@router.get("")
def release_list(request: Request, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    require_perm(auth, perm.VIEW, perm.ORDER_RELEASE)  # 생산리더는 영업 조회 없이 (12/18)
    return _page(request, db, None)


@router.get("/{run_id}")
def release_detail(
    request: Request, run_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.VIEW, perm.ORDER_RELEASE)  # 생산리더는 영업 조회 없이 (12/18)
    run = db.get(ReleaseRun, run_id)
    if run is None:
        raise NotFoundError("실행 기록을 찾을 수 없어요.")
    return _page(request, db, run)
