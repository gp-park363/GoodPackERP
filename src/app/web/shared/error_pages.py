"""처리하지 못한 오류를 기록하고 오류 번호를 보여 준다 (12/23 묶음 3).

인증 미들웨어 바깥에 둔다. 응답을 아직 보내지 않았으면 오류 번호가 담긴 응답을 보내고,
이미 보내기 시작했으면 기록만 하고 다시 던진다. 개발 서버에서도 같은 화면을 보여 주고,
전체 추적(값 포함)은 서버 로그에만 남긴다.
"""

import json
import logging
from html import escape
from typing import Any

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core import errorlog
from app.web.shared.auth import client_ip

log = logging.getLogger("goodpack.error")


def message(error_id: int | None) -> str:
    if error_id is None:
        return "문제가 생겨 처리하지 못했어요. 잠시 뒤 다시 해 주세요."
    return (
        f"문제가 생겨 처리하지 못했어요. 시스템 관리자에게 오류 번호 {errorlog.number(error_id)}를 "
        "알려 주세요."
    )


def error_page(request: Request, error_id: int | None) -> Response:
    text = message(error_id)
    if request.headers.get("HX-Request") == "true":
        return Response(
            status_code=500,
            headers={
                "HX-Trigger": json.dumps({"toast": {"message": text, "tone": "error"}}),
                "HX-Reswap": "none",
            },
        )
    num = f"<p><b>오류 번호 {errorlog.number(error_id)}</b></p>" if error_id else ""
    return HTMLResponse(
        '<!doctype html><html lang="ko"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>오류</title>"
        '<body style="font-family:sans-serif;max-width:560px;margin:15vh auto;padding:0 20px;'
        'line-height:1.6">'
        f'<h1 style="font-size:20px">문제가 생겼어요</h1><p>{escape(text)}</p>{num}'
        '<p><a href="/">처음 화면으로</a></p>'
        "</body></html>",
        status_code=500,
    )


class ErrorLogMiddleware:
    def __init__(self, app: ASGIApp, *, source: str) -> None:
        self.app = app
        self.source = source

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def _send(msg: Message) -> None:
            nonlocal started
            if msg["type"] == "http.response.start":
                started = True
            await send(msg)

        try:
            await self.app(scope, receive, _send)
        except Exception as exc:
            request = Request(scope)
            auth: Any = scope.get("state", {}).get("auth")
            route = getattr(scope.get("route"), "path", None)
            error_id = await run_in_threadpool(
                errorlog.record,
                exc,
                source=self.source,
                method=scope.get("method"),
                path=errorlog.safe_path(scope["path"], scope.get("query_string", b"").decode()),
                route=route,
                user_id=getattr(auth, "user_id", None),
                partner_id=getattr(auth, "partner_id", None),
                ip=client_ip(request),
            )
            if started:
                raise
            log.error("처리하지 못한 오류 %s", errorlog.number(error_id or 0), exc_info=exc)
            await error_page(request, error_id)(scope, receive, send)
