"""접속 기기. 화면 구성은 CSS(화면 폭)가 정하고, 서버가 먼저 알아야 하는 것(로그인 첫 화면,
번호 칸 자동 선택)만 여기서 본다 (plan/old/모바일·포털 반응형 검토.md, 12/21)."""

from fastapi import Request


def is_phone(request: Request) -> bool:
    """휴대폰 브라우저인지. 태블릿은 'Mobi'가 없거나(안드로이드) iPad로 알려 와서 빠진다."""
    ua = request.headers.get("user-agent", "")
    return "Mobi" in ua and "iPad" not in ua
