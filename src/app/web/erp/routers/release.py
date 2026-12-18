"""생산 확정 실행 결과 화면 (변경 검토 3.2): 실행마다 확정 n건, 미통과 n건과 이유. 수동 실행."""

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from app.core.auth.service import AuthInfo
from app.core.errors import NotFoundError
from app.domain.sales import permissions as perm
from app.domain.sales import release
from app.domain.sales.models import ReleaseRun
from app.web.erp.routers.masters import flash_redirect, require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/sales/release")


def _page(request: Request, db: DB, auth: AuthInfo, run: ReleaseRun | None) -> Response:
    runs = release.recent_runs(db)
    run = run or (runs[0] if runs else None)
    ctx: dict[str, Any] = {
        "page_title": "생산 확정",
        "runs": runs,
        "run": run,
        "state": release.STATE,
        "times": ", ".join(f"{t:%H:%M}" for t in release.release_times(db)),
        "can_release": auth.can(perm.ORDER_RELEASE),
    }
    return render(templates, request, "sales/release/list.html", ctx)


@router.get("")
def release_list(request: Request, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    require_perm(auth, perm.VIEW, perm.ORDER_RELEASE)  # 생산리더는 영업 조회 없이 (12/18)
    return _page(request, db, auth, None)


@router.get("/{run_id}")
def release_detail(
    request: Request, run_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.VIEW, perm.ORDER_RELEASE)  # 생산리더는 영업 조회 없이 (12/18)
    run = db.get(ReleaseRun, run_id)
    if run is None:
        raise NotFoundError("실행 기록을 찾을 수 없어요.")
    return _page(request, db, auth, run)


@router.post("/run")
def release_run(db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    """지금 전체 생산 확정 (급한 건). 스케줄잡과 같은 검사."""
    require_perm(auth, perm.ORDER_RELEASE)
    r = release.run(db)
    return flash_redirect(f"/sales/release/{r.id}", "release_done")
