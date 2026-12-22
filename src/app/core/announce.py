"""공지 (관리자 검토 5.2, 12/22): 점검·배포 예고 등을 화면 위쪽 띠로 보인다. ERP와 포털 따로.

- 게시 기간(시작~끝) 안에만 보인다. 끝을 비우면 내릴 때까지 보인다.
- 사용자가 띠를 닫으면 그 브라우저에서는 다시 안 보인다. 공지를 고치면 다시 보인다
  (static/js/app.js). 고정 공지는 닫아도 다음 화면에서 다시 보인다.
- 로그인 화면에도: 고른 앱의 로그인 화면에도 보인다 (로그인 전이라 누구나 본다).
- 관리는 운영 설정 권한(admin.settings). 화면은 web/erp/routers/announcements.py.
"""

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Boolean, CheckConstraint, DateTime, Text, case, false, or_, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.core import audit, clock
from app.core.db import AuditMixin, Base, IdMixin
from app.core.errors import BusinessError

APPS = {"erp": "ERP", "portal": "협력사 포털", "both": "ERP·포털"}
TONES = {"info": "안내", "warn": "주의 (점검·장애)"}
TITLE_MAX = 100


class AnnounceErrors(BusinessError):
    """칸별 오류 (화면이 칸 아래에 보인다)."""

    def __init__(self, errors: dict[str, str]) -> None:
        super().__init__("입력한 값을 확인해 주세요.", "; ".join(errors.values()))
        self.errors = errors


class Announcement(IdMixin, AuditMixin, Base):
    __tablename__ = "announcement"
    __table_args__ = (
        CheckConstraint("app IN ('erp','portal','both')", name="app"),
        CheckConstraint("tone IN ('info','warn')", name="tone"),
        CheckConstraint("ends_at IS NULL OR ends_at > starts_at", name="period"),
    )

    app: Mapped[str] = mapped_column(Text)  # 보일 곳
    tone: Mapped[str] = mapped_column(Text, default="info")
    title: Mapped[str] = mapped_column(Text)
    body: Mapped[str | None] = mapped_column(Text)  # 자세한 내용 (띠에서 펼쳐 본다)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    # 로그인 화면에도 (12/22): 고른 앱의 로그인 화면에도 보인다. 로그인 전이라 누구나 본다
    show_on_login: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # 고정 (12/22): 닫아도 기억하지 않아 다음 화면에서 다시 보인다
    # (기간 동안, 끝이 없으면 내릴 때까지)
    pinned: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())


def current(db: Session, app: str, *, login: bool = False) -> list[Announcement]:
    """지금 그 앱(login=True면 그 앱의 로그인 화면)에 보일 공지.
    고정·주의 먼저, 그다음 최근에 시작한 순."""
    now = clock.now()
    where = [
        Announcement.app.in_((app, "both")),
        Announcement.starts_at <= now,
        or_(Announcement.ends_at.is_(None), Announcement.ends_at > now),
    ]
    if login:
        where.append(Announcement.show_on_login.is_(True))
    return list(
        db.scalars(
            select(Announcement)
            .where(*where)
            .order_by(
                Announcement.pinned.desc(),
                case((Announcement.tone == "warn", 0), else_=1),
                Announcement.starts_at.desc(),
            )
        )
    )


def state(a: Announcement) -> str:
    now = clock.now()
    if a.starts_at > now:
        return "예정"
    if a.ends_at is not None and a.ends_at <= now:
        return "끝남"
    return "게시 중"


def _when(value: Any, label: str, errors: dict[str, str], name: str) -> datetime | None:
    """화면의 날짜·시각(datetime-local, 현지 시간) → UTC."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text).replace(tzinfo=clock.local_tz())
    except ValueError:
        errors[name] = f"{label}을(를) 날짜와 시각으로 넣어 주세요."
        return None


def _on(v: Any) -> bool:
    return str(v or "").lower() in ("on", "true", "1", "y")


def save(db: Session, values: dict[str, Any], a: Announcement | None = None) -> Announcement:
    """등록·수정. 시작을 비우면 지금부터."""
    errors: dict[str, str] = {}
    title = str(values.get("title") or "").strip()
    if not title:
        errors["title"] = "제목을 넣어 주세요."
    elif len(title) > TITLE_MAX:
        errors["title"] = f"제목은 {TITLE_MAX}자까지예요 (자세한 내용은 내용 칸에)."
    app = str(values.get("app") or "")
    if app not in APPS:
        errors["app"] = "보일 곳을 골라 주세요."
    tone = str(values.get("tone") or "info")
    if tone not in TONES:
        errors["tone"] = "구분을 골라 주세요."
    starts = _when(values.get("starts_at"), "시작", errors, "starts_at")
    ends = _when(values.get("ends_at"), "끝", errors, "ends_at")
    if starts is None and "starts_at" not in errors:
        starts = a.starts_at if a else clock.now()
    if ends and starts and ends <= starts:
        errors["ends_at"] = "끝은 시작보다 뒤여야 해요."
    if errors:
        raise AnnounceErrors(errors)
    assert starts is not None
    body = str(values.get("body") or "").strip() or None
    new = {"app": app, "tone": tone, "title": title, "body": body, "starts_at": starts}
    new["show_on_login"] = _on(values.get("show_on_login"))
    new["pinned"] = _on(values.get("pinned"))
    new["ends_at"] = ends
    if a is None:
        a = Announcement(**new)
        db.add(a)
        db.flush()
        audit.record(db, "create", "announcement", a.id, summary=title)
        return a
    before = _snapshot(a)
    for k, v in new.items():
        setattr(a, k, v)
    db.flush()
    audit.record(db, "update", "announcement", a.id, before=before, after=_snapshot(a))
    return a


def end_now(db: Session, a: Announcement) -> None:
    """지금 내리기: 끝을 지금으로. 시작 전 공지는 바로 끝난 공지가 된다."""
    now = clock.now()
    if a.ends_at is not None and a.ends_at <= now:
        raise BusinessError("이미 끝난 공지예요.")
    before = _snapshot(a)
    if a.starts_at >= now:
        a.starts_at = now - timedelta(seconds=1)
    a.ends_at = now
    db.flush()
    audit.record(db, "end", "announcement", a.id, before=before, after=_snapshot(a))


def _snapshot(a: Announcement) -> dict[str, Any]:
    return {
        "app": a.app,
        "tone": a.tone,
        "title": a.title,
        "body": a.body,
        "starts_at": a.starts_at.isoformat() if a.starts_at else None,
        "ends_at": a.ends_at.isoformat() if a.ends_at else None,
        "show_on_login": a.show_on_login,
        "pinned": a.pinned,
    }
