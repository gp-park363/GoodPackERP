"""시스템 관리: 운영 설정·번호 형식 (지금은 조회만, 변경 화면은 M1 이후)."""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response

from app.core import numbering, setting
from app.core.auth.permissions import ADMIN_SETTINGS
from app.core.auth.service import AuthInfo
from app.web.erp.templating import templates
from app.web.shared.auth import require
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/admin")


@router.get("/settings", response_class=HTMLResponse)
def settings_page(
    request: Request,
    db: DB,
    _auth: AuthInfo = Depends(require(ADMIN_SETTINGS)),
) -> Response:
    return render(
        templates,
        request,
        "admin/settings.html",
        {
            "page_title": "운영 설정",
            "settings": setting.all_values(db),
            "formats": numbering.current_formats(db),
        },
    )
