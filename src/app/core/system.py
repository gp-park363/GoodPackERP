"""시스템 현황 (12/23 묶음 3, plan/old/관리자·시스템 운영·BI 검토와 개발 일정.md 5.2).

- 자동 작업·생산 확정·오류·백업·디스크·접속·버전을 한 번에 점검한다 (check).
- 주의로 바뀐 항목은 시스템 관리자(admin.system)에게 ERP 안 알림을 한 번 보낸다 (raise_alerts).
  **워커가 멈추면 워커가 알릴 수 없으므로** 웹(새 알림 확인·상태 주소)에서도 점검한다 (maybe_watch).
- 지난 자료 정리: 끝난 작업 큐 기록, 오래된 오류 기록, 끝난 세션 (cleanup).
- 백업 기록: 서버의 deploy/backup.sh와 개발 PC의 deploy/backup-pull.sh가 backup_log에 남긴다.
"""

import os
import shutil
import subprocess
import threading
import time as _time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, cast

from croniter import croniter  # pyright: ignore[reportMissingTypeStubs]
from sqlalchemy import (
    BigInteger,
    Boolean,
    CursorResult,
    DateTime,
    Text,
    delete,
    func,
    select,
    text,
    true,
)
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.core import audit, clock, notify, setting
from app.core.config import get_settings
from app.core.db import Base, IdMixin
from app.core.errorlog import ErrorLog

STARTED_AT = clock.now()  # 이 프로세스가 뜬 시각 (배포·재시작 시각)


@dataclass(frozen=True)
class Task:
    label: str
    cron: str
    grace_min: int = 10  # 예정 시각부터 이만큼 지나도 성공이 없으면 늦음


# 자동 작업 (worker.py가 이 cron으로 등록한다)
TASKS: dict[str, Task] = {
    "notify.deliver_pending": Task("바로채널 알림 발송", "* * * * *"),
    "sales.release": Task("생산 확정 (정해진 시각)", "*/5 * * * *"),
    "progress.handoffs": Task("진행 차례·막힘 알림", "*/5 * * * *"),
    "production.design_due": Task("디자인 컨펌 기한 알림", "0 8 * * *", 30),
    "notify.purge_read": Task("읽은 알림 정리", "0 4 * * *", 30),
    "system.watch": Task("시스템 점검·주의 알림", "*/5 * * * *"),
    "system.cleanup": Task("지난 자료 정리", "30 4 * * *", 30),
    "sales.quote_plates": Task("만료 견적 판 정리", "40 4 * * *", 30),
}


def cron_text(cron: str) -> str:
    """화면에 보일 실행 주기 (분 시 * * * 꼴만, 나머지는 식 그대로)."""
    parts = cron.split()
    if len(parts) != 5 or parts[2:] != ["*", "*", "*"]:
        return cron
    minute, hour = parts[:2]
    if minute == "*" and hour == "*":
        return "1분마다"
    if minute.startswith("*/") and hour == "*":
        return f"{minute[2:]}분마다"
    if minute.isdigit() and hour.isdigit():
        return f"매일 {int(hour):02d}:{int(minute):02d}"
    return cron


WORKER_STALE = timedelta(minutes=3)  # procrastinate 워커는 10초마다 살아 있음을 남긴다


class BackupLog(IdMixin, Base):
    """백업 기록. kind=backup(서버에서 만든 백업) / copy(서버 밖으로 받아 둠)."""

    __tablename__ = "backup_log"

    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    kind: Mapped[str] = mapped_column(Text)
    name: Mapped[str | None] = mapped_column(Text)
    bytes: Mapped[int | None] = mapped_column(BigInteger)
    place: Mapped[str | None] = mapped_column(Text)  # 받아 둔 곳 (copy)
    ok: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    note: Mapped[str | None] = mapped_column(Text)


class SystemAlert(Base):
    """주의 알림 상태. 주의로 바뀔 때 한 번만 알리고, 정상으로 돌아오면 다시 알릴 수 있게 한다."""

    __tablename__ = "system_alert"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    active: Mapped[bool] = mapped_column(Boolean, default=False)
    message: Mapped[str | None] = mapped_column(Text)
    raised_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cleared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ================================================================ 점검


@dataclass
class Item:
    key: str
    label: str
    state: str  # ok / warn / info
    text: str
    detail: list[str] = field(default_factory=list)
    link: str | None = None
    alert: bool = True  # 주의일 때 시스템 관리자에게 알림

    @property
    def warn(self) -> bool:
        return self.state == "warn"


@dataclass
class TaskRow:
    name: str
    label: str
    cron: str
    when: str
    last_ok: datetime | None
    last_fail: datetime | None
    fails: int  # 최근 24시간 실패
    runs: int  # 최근 24시간 실행
    due: datetime  # 가장 최근 예정 시각
    state: str
    text: str


@dataclass
class Status:
    items: list[Item]
    tasks: list[TaskRow]
    worker_at: datetime | None
    releases: list[Any]
    backups: list[BackupLog]
    errors_today: int
    numbers: dict[str, Any]
    version: dict[str, str]

    @property
    def warns(self) -> list[Item]:
        return [i for i in self.items if i.warn]


def _prev_fire(cron: str, now: datetime) -> datetime:
    local = now.astimezone(clock.local_tz())
    prev = croniter(cron, local).get_prev(datetime)
    return prev  # type: ignore[no-any-return]


def worker_heartbeat(db: Session) -> datetime | None:
    return db.scalar(text("SELECT max(last_heartbeat) FROM procrastinate_workers"))


def task_rows(db: Session, now: datetime) -> list[TaskRow]:
    since = now - timedelta(hours=24)
    stats = {
        r.task_name: r
        for r in db.execute(
            text(
                """
                SELECT j.task_name,
                       max(e.at) FILTER (WHERE e.type = 'succeeded') AS last_ok,
                       max(e.at) FILTER (WHERE e.type = 'failed') AS last_fail,
                       count(*) FILTER (WHERE e.type = 'failed' AND e.at >= :since) AS fails,
                       count(*) FILTER (WHERE e.type IN ('succeeded', 'failed') AND e.at >= :since)
                         AS runs
                FROM procrastinate_events e JOIN procrastinate_jobs j ON j.id = e.job_id
                WHERE e.type IN ('succeeded', 'failed')
                GROUP BY j.task_name
                """
            ),
            {"since": since},
        )
    }
    out: list[TaskRow] = []
    for name, t in TASKS.items():
        r = stats.get(name)
        last_ok, last_fail = (r.last_ok, r.last_fail) if r else (None, None)
        # 여유 시간(grace)만큼 지난 예정 시각 중 가장 최근 것: 그 뒤로 성공이 없으면 늦음
        due = _prev_fire(t.cron, now - timedelta(minutes=t.grace_min))
        if last_fail and (last_ok is None or last_fail > last_ok):
            state, msg = "warn", "마지막 실행이 실패했어요"
        elif last_ok is None:
            state, msg = "info", "아직 실행 기록이 없어요"
        elif last_ok < due:
            state, msg = "warn", "예정 시각이 지났는데 실행되지 않았어요"
        else:
            state, msg = "ok", "정상"
        out.append(
            TaskRow(
                name=name,
                label=t.label,
                cron=t.cron,
                when=cron_text(t.cron),
                last_ok=last_ok,
                last_fail=last_fail,
                fails=r.fails if r else 0,
                runs=r.runs if r else 0,
                due=due,
                state=state,
                text=msg,
            )
        )
    return out


def _bytes(n: int | None) -> str:
    if n is None:
        return "—"
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:,.0f}{unit}" if unit == "B" else f"{size:,.1f}{unit}"
        size /= 1024
    return f"{size:,.1f}TB"


def human_bytes(n: int | None) -> str:
    return _bytes(n)


def _ago(at: datetime | None, now: datetime) -> str:
    if at is None:
        return "없음"
    mins = int((now - at).total_seconds() // 60)
    if mins < 1:
        return "방금"
    if mins < 60:
        return f"{mins}분 전"
    if mins < 60 * 48:
        return f"{mins // 60}시간 전"
    return f"{mins // (60 * 24)}일 전"


def version() -> dict[str, str]:
    """배포한 커밋. 이미지에는 빌드 때 GP_GIT_* 값을 넣고, 개발 PC는 git에서 읽는다."""
    commit, when = os.environ.get("GP_GIT_COMMIT", ""), os.environ.get("GP_GIT_TIME", "")
    subject = os.environ.get("GP_GIT_SUBJECT", "")
    if not commit:
        try:
            out = subprocess.run(
                ["git", "log", "-1", "--format=%h%n%ci%n%s"],
                capture_output=True,
                text=True,
                timeout=2,
                check=True,
            ).stdout.splitlines()
            commit, when, subject = [*out, "", "", ""][:3]
        except OSError, subprocess.SubprocessError:
            pass
    return {
        "commit": commit or "알 수 없음",
        "time": when,
        "subject": subject,
        "started": f"{STARTED_AT.astimezone(clock.local_tz()):%Y-%m-%d %H:%M}",
        "env": get_settings().env,
    }


def _disk() -> tuple[int, int] | None:
    root = get_settings().file_root
    path = root if root.exists() else root.parent if root.parent.exists() else None
    if path is None:
        return None
    u = shutil.disk_usage(path)
    return u.free, u.total


def check(db: Session, now: datetime | None = None) -> Status:
    from app.core.auth.models import AppUser, UserSession
    from app.core.files import FileObject
    from app.domain.sales import release
    from app.domain.sales.models import ReleaseRun

    now = now or clock.now()
    prod = get_settings().env == "prod"
    items: list[Item] = []

    # 자동 작업
    hb = worker_heartbeat(db)
    tasks = task_rows(db, now)
    if hb is None or now - hb > WORKER_STALE:
        items.append(
            Item(
                "worker",
                "자동 작업",
                "warn",
                f"자동 작업이 멈췄어요 (마지막 응답 {_ago(hb, now)})",
                [
                    "알림 발송·생산 확정·진행 알림이 모두 멈춰 있어요. "
                    "서버에서 워커를 다시 띄워 주세요."
                ],
                "/admin/system#tasks",
            )
        )
    else:
        bad = [t for t in tasks if t.state == "warn"]
        items.append(
            Item(
                "tasks",
                "자동 작업",
                "warn" if bad else "ok",
                f"주의 {len(bad)}개" if bad else f"{len(tasks)}개 정상",
                [f"{t.label}: {t.text}" for t in bad],
                "/admin/system#tasks",
            )
        )

    # 생산 확정: 오늘 지난 시각 실행
    local = now.astimezone(clock.local_tz())
    today = local.date().isoformat()
    runs = list(
        db.scalars(
            select(ReleaseRun)
            .where(ReleaseRun.kind == "schedule", ReleaseRun.slot.like(f"{today} %"))
            .order_by(ReleaseRun.id)
        )
    )
    slot = release.due_slot(db, now)
    done = {r.slot for r in runs}
    missing = None
    if slot is not None and slot not in done:
        slot_at = datetime.fromisoformat(slot).replace(tzinfo=clock.local_tz())
        if now - slot_at > timedelta(minutes=15):
            missing = slot[-5:]
    times = ", ".join(f"{t:%H:%M}" for t in release.release_times(db))
    if missing:
        items.append(
            Item(
                "release",
                "생산 확정",
                "warn",
                f"오늘 {missing} 생산 확정이 실행되지 않았어요",
                ["자동 작업이 멈췄는지 먼저 보세요. 생산 확정 화면에서 지금 실행할 수 있어요."],
                "/sales/release",
            )
        )
    else:
        ran = ", ".join(
            f"{(r.slot or '')[-5:]} 확정 {r.released}·대기 {r.waiting}·실패 {r.failed}"
            for r in runs
        )
        items.append(
            Item(
                "release",
                "생산 확정",
                "ok",
                ran or (f"오늘 실행 전 (정해진 시각 {times})" if times else "정해진 시각 없음"),
                link="/sales/release",
            )
        )

    # 오류
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    errors_today = db.scalar(select(func.count()).where(ErrorLog.occurred_at >= start)) or 0
    kinds = db.scalar(
        select(func.count(func.distinct(ErrorLog.fingerprint))).where(ErrorLog.occurred_at >= start)
    )
    items.append(
        Item(
            "errors",
            "오류",
            "warn" if errors_today else "ok",
            f"오늘 {errors_today}건 ({kinds}종류)" if errors_today else "오늘 0건",
            link="/admin/errors",
            alert=False,  # 새 오류는 기록할 때 바로 알린다 (errorlog.notify_new)
        )
    )

    # 백업
    backups = list(db.scalars(select(BackupLog).order_by(BackupLog.id.desc()).limit(10)))
    last_b = next((b for b in backups if b.kind == "backup" and b.ok), None)
    last_c = next((b for b in backups if b.kind == "copy" and b.ok), None)
    if last_b is None:
        last_b = db.scalar(
            select(BackupLog)
            .where(BackupLog.kind == "backup", BackupLog.ok.is_(True))
            .order_by(BackupLog.id.desc())
            .limit(1)
        )
    if last_c is None:
        last_c = db.scalar(
            select(BackupLog)
            .where(BackupLog.kind == "copy", BackupLog.ok.is_(True))
            .order_by(BackupLog.id.desc())
            .limit(1)
        )
    b_hours, c_hours = (
        setting.get(db, setting.SYSTEM_BACKUP_HOURS),
        setting.get(db, setting.SYSTEM_COPY_HOURS),
    )
    b_late = last_b is None or now - last_b.occurred_at > timedelta(hours=b_hours)
    c_late = last_c is None or now - last_c.occurred_at > timedelta(hours=c_hours)
    detail = [
        f"서버 백업: {_ago(last_b.occurred_at, now)} · {_bytes(last_b.bytes)}"
        if last_b
        else "서버 백업: 기록 없음",
        f"서버 밖 복사: {_ago(last_c.occurred_at, now)}"
        + (f" · {last_c.place}" if last_c.place else "")
        if last_c
        else "서버 밖 복사: 기록 없음",
    ]
    if prod:
        warn = b_late or c_late
        msg = (
            f"{b_hours}시간 넘게 서버 백업이 없어요"
            if b_late
            else f"{c_hours}시간 넘게 서버 밖으로 받아 두지 않았어요"
            if c_late
            else "정상"
        )
        items.append(Item("backup", "백업", "warn" if warn else "ok", msg, detail))
    else:
        items.append(
            Item("backup", "백업", "info", "운영 서버에서만 백업해요", detail, alert=False)
        )

    # 디스크·파일
    disk = _disk()
    files_bytes = db.scalar(select(func.coalesce(func.sum(FileObject.size), 0))) or 0
    db_bytes = db.scalar(text("SELECT pg_database_size(current_database())"))
    pct = setting.get(db, setting.SYSTEM_DISK_WARN_PCT)
    if disk:
        free, total = disk
        left = free * 100 // max(total, 1)
        items.append(
            Item(
                "disk",
                "디스크·파일",
                "warn" if left < pct else "ok",
                f"남은 용량 {_bytes(free)} ({left}%)",
                [f"첨부 파일 {_bytes(files_bytes)}", f"DB {_bytes(db_bytes)}"],
            )
        )
    else:
        items.append(Item("disk", "디스크·파일", "info", "파일 폴더를 찾을 수 없어요", alert=False))

    # 접속
    active_since = now - timedelta(minutes=30)
    sessions = dict(
        db.execute(
            select(UserSession.app, func.count(func.distinct(UserSession.user_id)))
            .where(
                UserSession.revoked_at.is_(None),
                UserSession.expires_at > now,
                UserSession.last_seen_at >= active_since,
            )
            .group_by(UserSession.app)
        ).all()
    )
    locked = db.scalar(select(func.count()).where(AppUser.locked_until > now)) or 0
    fails = (
        db.scalar(
            select(func.count()).where(
                audit.AuditLog.action == "login_failed",
                audit.AuditLog.occurred_at >= now - timedelta(hours=1),
            )
        )
        or 0
    )
    fail_warn = setting.get(db, setting.SYSTEM_LOGIN_FAIL_WARN)
    items.append(
        Item(
            "access",
            "접속",
            "warn" if fails >= fail_warn else "ok",
            f"ERP {sessions.get('erp', 0)}명 · 포털 {sessions.get('portal', 0)}명 (최근 30분)",
            [f"잠긴 계정 {locked}개", f"최근 1시간 로그인 실패 {fails}번"],
            "/admin/sessions",
        )
    )

    audit_rows = db.scalar(select(func.count()).select_from(audit.AuditLog)) or 0
    audit_bytes = db.scalar(text("SELECT pg_total_relation_size('audit_log')"))
    return Status(
        items=items,
        tasks=tasks,
        worker_at=hb,
        releases=runs,
        backups=backups,
        errors_today=errors_today,
        numbers={
            "audit_rows": audit_rows,
            "audit_bytes": _bytes(audit_bytes),
            "db_bytes": _bytes(db_bytes),
            "files_bytes": _bytes(files_bytes),
            "jobs": db.scalar(text("SELECT count(*) FROM procrastinate_jobs")) or 0,
            "sessions": db.scalar(select(func.count()).select_from(UserSession)) or 0,
            "errors": db.scalar(select(func.count()).select_from(ErrorLog)) or 0,
        },
        version=version(),
    )


# ================================================================ 주의 알림


def admins(db: Session) -> list[int]:
    from app.core.auth.permissions import ADMIN_SYSTEM
    from app.core.auth.service import users_with_permission

    return users_with_permission(db, ADMIN_SYSTEM)


def raise_alerts(db: Session, status: Status) -> int:
    """주의로 바뀐 항목만 시스템 관리자에게 알린다. 보낸 알림 수."""
    now = clock.now()
    rows = {a.key: a for a in db.scalars(select(SystemAlert))}
    sent = 0
    to = None
    for it in status.items:
        if not it.alert:
            continue
        row = rows.get(it.key)
        if it.warn:
            if row is not None and row.active:
                continue
            row = row or SystemAlert(key=it.key)
            row.active, row.message, row.raised_at = True, it.text, now
            db.add(row)
            to = admins(db) if to is None else to
            if to:
                notify.notify(
                    db,
                    "system.warn",
                    f"시스템 주의: {it.label} — {it.text}",
                    body="\n".join(it.detail) or None,
                    link=it.link or "/admin/system",
                    user_ids=to,
                )
                sent += 1
        elif row is not None and row.active:
            row.active, row.cleared_at = False, now
    db.flush()
    return sent


def watch(db: Session) -> int:
    return raise_alerts(db, check(db))


_last_watch = 0.0
_watch_lock = threading.Lock()
WEB_WATCH_SECONDS = 300


def maybe_watch() -> None:
    """웹에서 5분에 한 번 점검한다 (프로세스마다). 워커가 멈춰도 알림이 가게 한다. 실패는 조용히."""
    global _last_watch
    with _watch_lock:
        if _time.monotonic() - _last_watch < WEB_WATCH_SECONDS:
            return
        _last_watch = _time.monotonic()
    from app.core.db import SessionLocal

    try:
        with SessionLocal.begin() as db:
            # 여러 웹 프로세스가 같이 돌려도 한 번만 (트랜잭션 잠금, 못 잡으면 건너뜀)
            if db.scalar(text("SELECT pg_try_advisory_xact_lock(81723001)")):
                watch(db)
    except Exception:
        import logging

        logging.getLogger("goodpack.system").exception("시스템 점검 실패")


# ================================================================ 지난 자료 정리


def cleanup(db: Session, now: datetime | None = None) -> dict[str, int]:
    """끝난 작업 큐 기록, 오래된 오류, 끝난 세션을 지운다. 감사 기록은 지우지 않는다 (12/23)."""
    from app.core.auth.models import UserSession

    now = now or clock.now()
    jobs_before = now - timedelta(days=setting.get(db, setting.SYSTEM_JOB_KEEP_DAYS))
    errors_before = now - timedelta(days=setting.get(db, setting.SYSTEM_ERROR_KEEP_DAYS))
    sessions_before = now - timedelta(days=setting.get(db, setting.SYSTEM_SESSION_KEEP_DAYS))
    jobs = _count(
        db,
        text(
            """
            DELETE FROM procrastinate_jobs j
            WHERE j.status IN ('succeeded', 'failed', 'cancelled', 'aborted')
              AND NOT EXISTS (
                SELECT 1 FROM procrastinate_events e
                WHERE e.job_id = j.id AND e.at >= :before)
            """
        ),
        {"before": jobs_before},
    )
    errors = _count(db, delete(ErrorLog).where(ErrorLog.occurred_at < errors_before))
    sessions = _count(
        db,
        delete(UserSession).where(
            (UserSession.expires_at < sessions_before) | (UserSession.revoked_at < sessions_before)
        ),
    )
    return {"jobs": jobs, "errors": errors, "sessions": sessions}


def _count(db: Session, stmt: Any, params: dict[str, Any] | None = None) -> int:
    return cast(CursorResult[Any], db.execute(stmt, params)).rowcount or 0


def record_backup(
    db: Session,
    kind: str,
    name: str | None,
    size: int | None,
    *,
    place: str | None = None,
    ok: bool = True,
    note: str | None = None,
) -> BackupLog:
    row = BackupLog(kind=kind, name=name, bytes=size, place=place, ok=ok, note=note)
    db.add(row)
    db.flush()
    return row
