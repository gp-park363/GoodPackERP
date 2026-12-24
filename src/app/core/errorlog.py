"""예상하지 못한 오류 기록 (12/23 묶음 3, plan/old/관리자·시스템 운영·BI 검토와 개발 일정.md 5.2).

- 웹(ERP·포털)에서 처리하지 못한 예외와 자동 작업의 실패를 error_log에 남긴다.
- 사용자 화면에는 오류 번호(E + id)를 보여 줘 문의 때 바로 찾는다.
- 같은 오류는 fingerprint(예외 종류 + 앱 코드의 마지막 위치 + 화면 주소 틀)로 묶는다.
- **입력한 값과 비밀번호는 남기지 않는다.** 폼·본문은 읽지 않고, 주소의 조회 값 중 민감한 이름은
  가리고, DB 오류는 SQL·바인드 값 없이 첫 줄만 남긴다. 화면 코드의 지역 변수도 남기지 않는다.
- 기록은 따로 연 세션으로 바로 커밋한다 (실패한 요청의 트랜잭션은 되돌려지므로).
"""

import hashlib
import logging
import sysconfig
import traceback
from datetime import datetime, timedelta
from urllib.parse import parse_qsl, urlencode

from sqlalchemy import BigInteger, DateTime, Index, Text, func, select
from sqlalchemy.exc import DBAPIError, StatementError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.core.db import Base, IdMixin

log = logging.getLogger("goodpack.error")

SOURCES = {"erp": "ERP", "portal": "포털", "worker": "자동 작업"}
_SECRET_KEYS = ("pass", "token", "secret", "csrf", "key", "code_verifier", "sig")
_APP_DIR = "/app/"  # 짧게 보일 경로의 시작 (src/app/… → app/…)
_STDLIB = sysconfig.get_paths()["stdlib"]


class ErrorLog(IdMixin, Base):
    __tablename__ = "error_log"
    __table_args__ = (Index("ix_error_log_fingerprint_at", "fingerprint", "occurred_at"),)

    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    source: Mapped[str] = mapped_column(Text)  # erp / portal / worker
    fingerprint: Mapped[str] = mapped_column(Text)
    exc_type: Mapped[str] = mapped_column(Text)
    message: Mapped[str | None] = mapped_column(Text)
    where: Mapped[str | None] = mapped_column(Text)  # 앱 코드의 마지막 위치 (파일:줄 함수)
    trace: Mapped[str | None] = mapped_column(Text)  # 호출 위치만 (값 없음)
    method: Mapped[str | None] = mapped_column(Text)
    path: Mapped[str | None] = mapped_column(Text)  # 조회 값 중 민감한 것은 가림
    route: Mapped[str | None] = mapped_column(Text)  # 주소 틀 (/orders/{order_id})
    task: Mapped[str | None] = mapped_column(Text)  # 자동 작업 이름
    user_id: Mapped[int | None] = mapped_column(BigInteger)
    partner_id: Mapped[int | None] = mapped_column(BigInteger)
    ip: Mapped[str | None] = mapped_column(Text)

    @property
    def number(self) -> str:
        return number(self.id)


def number(error_id: int) -> str:
    return f"E{error_id}"


def parse_number(text: str) -> int | None:
    t = text.strip().upper().removeprefix("E")
    return int(t) if t.isdigit() and len(t) < 18 else None


def safe_message(exc: BaseException) -> str:
    """화면·기록에 남길 오류 문구. DB 오류는 SQL과 값을 빼고 드라이버 문구의 첫 줄만."""
    if isinstance(exc, DBAPIError) and exc.orig is not None:
        text = (
            f"{type(exc.orig).__name__}: {str(exc.orig).splitlines()[0] if str(exc.orig) else ''}"
        )
    elif isinstance(exc, StatementError):
        text = type(exc.orig).__name__ if exc.orig is not None else "StatementError"
    else:
        text = str(exc)
    return text[:1000]


def safe_path(path: str, query: str = "") -> str:
    if not query:
        return path[:1000]
    pairs = [
        (k, "***" if any(s in k.lower() for s in _SECRET_KEYS) else v[:100])
        for k, v in parse_qsl(query, keep_blank_values=True)
    ]
    return f"{path}?{urlencode(pairs)}"[:1000]


def _frames(exc: BaseException) -> list[traceback.FrameSummary]:
    return list(traceback.extract_tb(exc.__traceback__))


def _ours(filename: str) -> bool:
    """우리 코드(라이브러리·표준 라이브러리 아님)인 프레임."""
    return "/site-packages/" not in filename and not filename.startswith(_STDLIB)


def _short(f: traceback.FrameSummary) -> str:
    name = f.filename
    i = name.rfind(_APP_DIR)
    name = name[i + 1 :] if i >= 0 else name.rsplit("/", 1)[-1]
    return f"{name}:{f.lineno} {f.name}"


def describe(exc: BaseException) -> tuple[str, str, str]:
    """(예외 종류, 앱 코드의 마지막 위치, 호출 위치 목록). 줄의 코드·값은 넣지 않는다."""
    frames = _frames(exc)
    mine = [f for f in frames if _ours(f.filename)]
    where = _short(mine[-1]) if mine else (_short(frames[-1]) if frames else "")
    trace = "\n".join(_short(f) for f in frames[-40:])
    chain = exc.__cause__ or exc.__context__
    if chain is not None and not exc.__suppress_context__:
        trace += f"\n(앞선 오류: {type(chain).__name__})"
    return f"{type(exc).__module__}.{type(exc).__qualname__}", where, trace


def fingerprint(exc_type: str, where: str, route: str | None, task: str | None) -> str:
    key = "|".join(
        (exc_type, where.split(":")[0] + ":" + where.split(" ")[-1], route or "", task or "")
    )
    return hashlib.sha1(key.encode()).hexdigest()[:16]


def notify_new(db: Session, row: ErrorLog) -> bool:
    """처음 보는 오류(같은 묶음이 24시간 안에 없었음)면 시스템 관리자에게 알린다."""
    from app.core import notify
    from app.core.system import admins

    seen = db.scalar(
        select(ErrorLog.id)
        .where(
            ErrorLog.fingerprint == row.fingerprint,
            ErrorLog.id != row.id,
            ErrorLog.occurred_at >= func.now() - timedelta(hours=24),
        )
        .limit(1)
    )
    if seen is not None:
        return False
    to = admins(db)
    if not to:
        return False
    place = (row.task and f"자동 작업 {row.task}") or row.route or row.path or ""
    notify.notify(
        db,
        "system.error",
        f"새 오류 {row.number}: {row.exc_type.rsplit('.', 1)[-1]} · "
        f"{SOURCES.get(row.source, row.source)} {place}",
        body=row.message,
        link=f"/admin/errors/{row.id}",
        user_ids=to,
    )
    return True


def record(
    exc: BaseException,
    *,
    source: str,
    method: str | None = None,
    path: str | None = None,
    route: str | None = None,
    task: str | None = None,
    user_id: int | None = None,
    partner_id: int | None = None,
    ip: str | None = None,
) -> int | None:
    """오류를 따로 연 세션으로 남기고 번호(id)를 돌려준다. 기록마저 실패하면 서버 로그에만."""
    from app.core.db import SessionLocal

    exc_type, where, trace = describe(exc)
    row = ErrorLog(
        source=source,
        fingerprint=fingerprint(exc_type, where, route, task),
        exc_type=exc_type,
        message=safe_message(exc),
        where=where,
        trace=trace,
        method=method,
        path=path,
        route=route,
        task=task,
        user_id=user_id,
        partner_id=partner_id,
        ip=ip,
    )
    try:
        with SessionLocal.begin() as db:
            db.add(row)
            db.flush()
            error_id = row.id
            notify_new(db, row)
    except Exception:
        log.exception("오류 기록 실패")
        return None
    log.error("오류 %s %s %s", number(error_id), exc_type, where)
    return error_id
