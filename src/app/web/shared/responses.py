"""공통 응답 (오류 토스트, HTMX 이동)."""

import json
from html import escape

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app.core.errors import BusinessError


def is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


def error_response(request: Request, err: BusinessError) -> Response:
    """HTMX 요청이면 화면은 그대로 두고 토스트로 알린다. 폼 검증 오류(필드별 표시)는
    라우터가 직접 422 + 오류가 표시된 폼 조각으로 돌려준다 (개발 계획 3.3)."""
    if is_htmx(request):
        return Response(
            status_code=err.status_code,
            headers={
                "HX-Trigger": json.dumps({"toast": {"message": err.display(), "tone": "error"}}),
                "HX-Reswap": "none",
            },
        )
    # viewport가 없으면 휴대폰에서 글자가 아주 작게 나온다 (12/21)
    return HTMLResponse(
        '<!doctype html><html lang="ko"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<p>{escape(err.display())}</p></html>",
        status_code=err.status_code,
    )


def redirect(request: Request, url: str) -> Response:
    """HTMX 요청이면 HX-Redirect(전체 페이지 이동), 아니면 303."""
    if is_htmx(request):
        return Response(status_code=200, headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)
