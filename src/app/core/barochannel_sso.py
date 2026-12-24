"""바로채널 링크 로그인 (12/22, plan/old/sso_integration_guide.md).

ERP에 로그인한 사람의 이메일로 바로채널 /sso/erp 링크를 서명한다.
링크는 60초만 쓸 수 있으므로 버튼을 누른 그때 만든다. 키는 서버에만 둔다.
"""

import hashlib
import hmac
import secrets
import time
from urllib.parse import urlencode


def safe_next(path: str | None) -> str:
    """바로채널 안의 경로만 넘긴다. 다른 사이트 주소는 빈 값(첫 화면)."""
    if not path or not path.startswith("/") or path.startswith("//") or "\\" in path:
        return ""
    return path


def sso_link(
    base: str, secret: str, email: str, next_path: str = "", *, now: float | None = None
) -> str:
    ts = str(int(time.time() if now is None else now))
    nonce = secrets.token_urlsafe(24)  # 32자, 영문·숫자·_-
    message = f"{ts}.{nonce}.{email}.{next_path}".encode()
    sig = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    query = {"email": email, "ts": ts, "nonce": nonce, "next": next_path, "sig": sig}
    return f"{base.rstrip('/')}/sso/erp?{urlencode(query)}"
