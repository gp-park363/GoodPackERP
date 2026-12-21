"""로그인·로그아웃 화면 (내부 ERP·포털 공용)."""

from collections.abc import Callable

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import Response
from jinja2_fragments.fastapi import Jinja2Blocks
from sqlalchemy.orm import Session

from app.core.auth.service import (
    AppName,
    AuthInfo,
    LoginError,
    authenticate,
    create_session,
    revoke_session,
)
from app.web.shared.auth import _client_ip, cookie_name, current_auth, set_session_cookie
from app.web.shared.deps import DB
from app.web.shared.responses import redirect
from app.web.shared.templating import render

# 앱의 첫 화면 주소: (요청, DB, 사용자 ID) → 주소. ERP는 기기·역할에 따라 다르다 (12/21)
Landing = Callable[[Request, Session, int], str]


def home_landing(_request: Request, _db: Session, _user_id: int) -> str:
    return "/"


def _safe_next(next_: str | None, landing: str = "/") -> str:
    """로그인 후 이동 주소는 같은 사이트 경로만 허용 (열린 리다이렉트 방지).
    따로 가려던 곳이 없으면('/') 앱의 첫 화면으로 (ERP: 진행 현황, 12/18)."""
    if (
        next_
        and next_ != "/"
        and next_.startswith("/")
        and not next_.startswith("//")
        and "\\" not in next_
    ):
        return next_
    return landing


def make_auth_router(
    app: AppName, templates: Jinja2Blocks, app_title: str, landing: Landing = home_landing
) -> APIRouter:
    router = APIRouter()

    def page(
        request: Request,
        *,
        error: str | None = None,
        login: str = "",
        next_: str = "/",
        status_code: int = 200,
    ) -> Response:
        return render(
            templates,
            request,
            "login.html",
            {
                "page_title": "로그인",
                "app_title": app_title,
                "app": app,
                "error": error,
                "login": login,
                "next": next_,
            },
            status_code=status_code,
            block="login_form",
        )

    @router.get("/login")
    def login_form(request: Request, db: DB, next: str | None = None) -> Response:
        auth: AuthInfo | None = getattr(request.state, "auth", None)
        if auth:
            return redirect(request, _safe_next(next, landing(request, db, auth.user_id)))
        return page(request, next_=_safe_next(next))

    @router.post("/login")
    def login(
        request: Request,
        db: DB,
        login: str = Form(""),
        password: str = Form(""),
        next: str = Form("/"),
    ) -> Response:
        ip = _client_ip(request)
        try:
            user = authenticate(db, login, password, app, ip)
        except LoginError as e:
            db.commit()  # 실패 횟수·잠금·감사 로그는 남긴다
            return page(
                request, error=e.display(), login=login, next_=_safe_next(next), status_code=422
            )
        token = create_session(db, user, app, ip, request.headers.get("user-agent"))
        response = redirect(request, _safe_next(next, landing(request, db, user.id)))
        set_session_cookie(response, app, token)
        return response

    @router.post("/logout")
    def logout(request: Request, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
        revoke_session(db, auth.session_id)
        response = redirect(request, "/login")
        response.delete_cookie(cookie_name(app), path="/")
        return response

    return router
