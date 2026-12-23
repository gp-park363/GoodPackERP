"""웹 인증: 세션 미들웨어, CSRF·출처 검사, 권한 의존성.

- 기본은 '로그인 필요'다. 로그인 없이 열리는 경로는 PUBLIC_PATHS에 명시한다.
- 상태를 바꾸는 요청(POST/PUT/PATCH/DELETE)은 X-CSRF-Token 헤더가 세션 토큰과 같아야 한다.
  화면 <body>의 hx-headers가 모든 HTMX 요청(hx-boost 폼 포함)에 붙인다.
- Origin 헤더가 있으면 같은 호스트인지 확인한다 (로그인 폼 포함).
- 요청 동안 core.context의 Actor를 설정해 감사 로그·created_by에 쓰인다.
"""

import hmac
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

from fastapi import Depends, Request
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.auth.service import AppName, AuthInfo, ForbiddenError, load_session
from app.core.config import get_settings
from app.core.context import Actor, acting_as
from app.core.db import SessionLocal
from app.core.errors import BusinessError
from app.web.shared.responses import error_response, redirect

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
PUBLIC_PATHS = ("/login", "/static/", "/healthz", "/healthz/jobs")
# 비밀번호를 바꿔야 하는 계정(첫 로그인·초기화 뒤)이 쓸 수 있는 경로 (12/21)
PASSWORD_CHANGE_PATHS = ("/me", "/me/password", "/logout")
# 화면이 1분마다 스스로 부르는 새 알림 확인 (12/21): 유휴 시간을 늘리지 않고, 로그인이 끝났어도
# 로그인 화면으로 보내지 않는다 (작성 중인 내용이 사라지지 않게)
POLL_PATH = "/notifications/poll"
CSRF_EXEMPT = ("/login",)  # 로그인 전에는 세션 토큰이 없다 → Origin 검사 + SameSite 쿠키로 보호


def cookie_name(app: AppName) -> str:
    # 테스트 서버는 운영과 같은 IP(포트만 다름)라 쿠키가 공유된다
    # → 이름을 나눠 서로 로그인을 덮지 않게
    suffix = "_staging" if get_settings().env == "staging" else ""
    return f"gp_{app}_session{suffix}"


def set_session_cookie(response, app: AppName, token: str) -> None:
    response.set_cookie(
        cookie_name(app),
        token,
        httponly=True,
        secure=get_settings().cookie_secure,
        samesite="lax",
        path="/",
    )


def _client_ip(request: Request) -> str | None:
    # 프록시(Caddy) 뒤에서는 uvicorn --proxy-headers 가 client를 실제 주소로 바꾼다.
    return request.client.host if request.client else None


client_ip = _client_ip


def _is_public(path: str) -> bool:
    return any(path == p or (p.endswith("/") and path.startswith(p)) for p in PUBLIC_PATHS)


def _origin_ok(request: Request) -> bool:
    origin = request.headers.get("origin") or request.headers.get("referer")
    if not origin or origin == "null":
        return origin is None  # Origin 없음(동일 출처 폼·테스트 클라이언트) 허용, "null"은 거부
    return urlsplit(origin).netloc == request.headers.get("host")


def _load(token: str, app: AppName, touch: bool) -> AuthInfo | None:
    with SessionLocal.begin() as db:
        return load_session(db, token, app, touch=touch)


class AuthMiddleware:
    def __init__(self, app: ASGIApp, *, app_name: AppName) -> None:
        self.app = app
        self.app_name: AppName = app_name

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        token = request.cookies.get(cookie_name(self.app_name))
        path = scope["path"]
        polling = path == POLL_PATH
        auth = await run_in_threadpool(_load, token, self.app_name, not polling) if token else None
        scope.setdefault("state", {})["auth"] = auth

        response = None
        if request.method not in SAFE_METHODS and not _origin_ok(request):
            response = error_response(request, ForbiddenError("다른 사이트에서 온 요청이에요."))
        elif polling and (auth is None or auth.must_change_password):
            response = Response(status_code=401)
        elif auth is None and not _is_public(path):
            if request.method in SAFE_METHODS:
                target = path + (
                    f"?{scope['query_string'].decode()}" if scope["query_string"] else ""
                )
                response = redirect(request, f"/login?next={quote(target)}")
            else:
                response = error_response(
                    request,
                    _SessionExpired("로그인이 끝났어요.", "다시 로그인해 주세요."),
                )
                if request.headers.get("HX-Request") == "true":
                    response.headers["HX-Redirect"] = "/login"
        elif (
            auth is not None
            and request.method not in SAFE_METHODS
            and path not in CSRF_EXEMPT
            and not hmac.compare_digest(request.headers.get("x-csrf-token", ""), auth.csrf_token)
        ):
            response = error_response(
                request,
                ForbiddenError("요청이 만료됐어요.", "화면을 새로 불러온 뒤 다시 해 주세요."),
            )
        elif (
            auth is not None
            and auth.must_change_password
            and path not in PASSWORD_CHANGE_PATHS
            and not _is_public(path)
        ):
            if request.method in SAFE_METHODS:
                response = redirect(request, "/me")
            else:
                response = error_response(request, ForbiddenError("비밀번호를 먼저 바꿔 주세요."))
                if request.headers.get("HX-Request") == "true":
                    response.headers["HX-Redirect"] = "/me"
        if response is not None:
            await response(scope, receive, send)
            return

        actor = (
            Actor(
                user_id=auth.user_id,
                partner_id=auth.partner_id,
                ip=_client_ip(request),
                label=auth.login,
            )
            if auth
            else Actor(ip=_client_ip(request), label="anonymous")
        )
        with acting_as(actor):
            await self.app(scope, receive, send)


class _SessionExpired(BusinessError):
    status_code = 401


# ------------------------------------------------------------ 라우터 의존성


def current_auth(request: Request) -> AuthInfo:
    auth: AuthInfo | None = getattr(request.state, "auth", None)
    if auth is None:
        raise _SessionExpired("로그인이 필요해요.")
    return auth


def require(*codes: str) -> Callable[..., AuthInfo]:
    """권한 검사 의존성 (여러 개면 하나라도). 예: `Depends(require(ADMIN_SETTINGS))`."""

    def dep(auth: AuthInfo = Depends(current_auth)) -> AuthInfo:
        if not auth.can_any(*codes):
            raise ForbiddenError()
        return auth

    return dep


@dataclass(frozen=True)
class PartnerContext:
    """포털 서비스 함수가 받는 협력사 범위 (개발 계획 3.1).

    포털의 모든 조회·입력 서비스는 이 값을 인자로 받아 partner_id 조건을 강제한다.
    """

    partner_id: int
    user_id: int


def partner_context(auth: AuthInfo = Depends(current_auth)) -> PartnerContext:
    if auth.partner_id is None:
        raise ForbiddenError("협력사 사용자만 쓸 수 있어요.")
    return PartnerContext(partner_id=auth.partner_id, user_id=auth.user_id)
