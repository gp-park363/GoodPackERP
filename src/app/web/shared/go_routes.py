"""바로채널 바로가기 (내부 ERP·포털 공용, 12/22).

GET /go/barochannel → 로그인한 본인 이메일로 서명한 바로채널 링크로 302.
설정(GP_BAROCHANNEL_WEB_URL·GP_BAROCHANNEL_SSO_SECRET)이 없으면 404.
이메일이 없으면 내 정보로 보내 이메일부터 저장하게 한다.
"""

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse

from app.core.auth import admin as svc
from app.core.auth.service import AuthInfo
from app.core.barochannel_sso import safe_next, sso_link
from app.core.config import get_settings
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB


def make_go_router() -> APIRouter:
    router = APIRouter()

    @router.get("/go/barochannel")
    def barochannel(
        db: DB, next: str = "", auth: AuthInfo = Depends(current_auth)
    ) -> RedirectResponse:
        s = get_settings()
        if not (s.barochannel_web_url and s.barochannel_sso_secret):
            raise HTTPException(404)
        if auth.kind == "partner" and not auth.barochannel_use:
            raise HTTPException(404)  # 협력사는 바로채널 사용으로 켠 계정만 (12/23)
        email = (svc.get_user(db, auth.user_id).email or "").strip()
        if not email:
            return RedirectResponse("/me?msg=baro_no_email", status_code=303)
        url = sso_link(
            s.barochannel_web_url,
            s.barochannel_sso_secret.get_secret_value(),
            email,
            safe_next(next),
        )
        # 링크는 한 번만 쓸 수 있다: 브라우저·프록시가 저장해 두지 않게
        return RedirectResponse(url, status_code=302, headers={"Cache-Control": "no-store"})

    return router
