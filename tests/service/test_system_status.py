"""시스템 현황·오류 기록·자동 작업 감시·지난 자료 정리 (12/23 묶음 3)."""

from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import audit, clock, errorlog, setting, system
from app.core.auth.models import AppUser, UserSession
from app.core.auth.service import create_user
from app.core.db import SessionLocal
from app.core.errorlog import ErrorLog
from app.core.notify import Notification
from app.web.erp.main import app
from app.web.shared.auth import PUBLIC_PATHS
from tests.service.test_masterdata_web import client, login_as, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db
KST = clock.local_tz()


@pytest.fixture
def boom() -> Iterator[list[int]]:
    """예외를 내는 임시 화면. 커밋된 오류 기록·알림은 끝나고 지운다."""

    def fail(request: Request) -> None:
        raise RuntimeError("부서진 화면")

    app.add_api_route("/__boom/{n}", fail, methods=["GET", "POST"])
    made: list[int] = []
    yield made
    app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", "") != "/__boom/{n}"]
    with SessionLocal.begin() as s:
        ids = list(s.scalars(select(ErrorLog.id).where(ErrorLog.route == "/__boom/{n}")))
        s.execute(
            delete(Notification).where(Notification.link.in_([f"/admin/errors/{i}" for i in ids]))
        )
        s.execute(delete(ErrorLog).where(ErrorLog.id.in_(ids)))


def _last_error(route: str) -> ErrorLog:
    with SessionLocal() as s:
        e = s.scalar(select(ErrorLog).where(ErrorLog.route == route).order_by(ErrorLog.id.desc()))
        assert e is not None
        s.expunge(e)
        return e


def test_error_number_page_and_toast(client: TestClient, boom: list[int]) -> None:  # noqa: F811
    r = client.get("/__boom/1?q=상자&password=비밀&token=abc")
    assert r.status_code == 500
    e = _last_error("/__boom/{n}")
    assert (
        f"오류 번호 {e.number}" in r.text and "부서진 화면" not in r.text
    )  # 내용은 화면에 안 보임
    assert e.source == "erp" and e.method == "GET" and e.user_id is not None
    assert e.path is not None and "password=%2A%2A%2A" in e.path and "token=%2A%2A%2A" in e.path
    assert "비밀" not in (e.path or "") and "abc" not in (e.path or "")
    assert e.exc_type == "builtins.RuntimeError" and e.message == "부서진 화면"
    assert "test_system_status.py" in (e.where or "") and "fail" in (e.where or "")
    assert "부서진" not in (e.trace or "")  # 호출 위치만, 값은 없음

    # HTMX: 화면은 그대로 두고 오류 번호 토스트
    r = client.post("/__boom/2", headers={"HX-Request": "true"}, data={"memo": "입력한 값"})
    assert r.status_code == 500 and r.headers["HX-Reswap"] == "none"
    e2 = _last_error("/__boom/{n}")
    assert e2.number in r.headers["HX-Trigger"] and "toast" in r.headers["HX-Trigger"]
    assert e2.fingerprint == e.fingerprint  # 같은 오류로 묶임
    assert "입력한 값" not in str(vars(e2))

    # 새 오류만 시스템 관리자에게 알린다 (같은 묶음이 24시간 안에 있었으면 다시 알리지 않음)
    with SessionLocal() as s:
        sent = list(
            s.scalars(select(Notification).where(Notification.link == f"/admin/errors/{e.id}"))
        )
        again = list(
            s.scalars(select(Notification).where(Notification.link == f"/admin/errors/{e2.id}"))
        )
    assert sent and sent[0].kind == "system.error" and e.number in sent[0].title
    assert again == []


def test_db_error_message_has_no_values() -> None:
    try:
        with SessionLocal.begin() as s:
            s.execute(
                text("INSERT INTO backup_log (kind, name, bytes) VALUES (:k, :n, :b)"),
                {"k": None, "n": "주민번호-123456", "b": 1},
            )
    except IntegrityError as exc:
        msg = errorlog.safe_message(exc)
    else:  # pragma: no cover
        raise AssertionError("NOT NULL 오류가 나야 한다")
    assert msg.startswith("NotNullViolation") and "123456" not in msg and "INSERT" not in msg


def test_error_screens(
    client: TestClient,  # noqa: F811
    boom: list[int],
    make_user: Callable[..., AppUser],
) -> None:
    client.get("/__boom/3")
    e = _last_error("/__boom/{n}")
    page = ok(client, "/admin/errors")
    assert e.number in page and "RuntimeError" in page
    r = client.get(f"/admin/errors?q={e.number}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/admin/errors/{e.id}"
    assert client.get(f"/admin/errors?q={e.id}", follow_redirects=False).status_code == 303
    detail = ok(client, f"/admin/errors/{e.id}")
    assert "/__boom/{n}" in detail and "호출 위치" in detail and "그날 이 사람의 기록" in detail
    assert client.get("/admin/errors/999999999").status_code == 404
    ok(client, "/admin/errors?source=worker&q=없는오류")
    # 영업은 못 본다
    sales = login_as(("sales",), make_user)
    for url in ("/admin/system", "/admin/errors", f"/admin/errors/{e.id}"):
        assert sales.get(url).status_code == 403


def test_system_page(client: TestClient) -> None:  # noqa: F811
    page = ok(client, "/admin/system")
    for word in (
        "한눈에 보기",
        "자동 작업",
        "생산 확정",
        "백업",
        "디스크",
        "접속",
        "버전",
        "감사 기록",
    ):
        assert word in page
    for name in system.TASKS:
        assert name in page
    assert "시스템 현황" in page and "오류 기록" in page  # 메뉴


def test_health_jobs_is_public_and_short(client: TestClient) -> None:  # noqa: F811
    assert "/healthz/jobs" in PUBLIC_PATHS
    r = TestClient(app).get("/healthz/jobs")  # 로그인 없이
    assert r.status_code in (200, 503)
    body = r.json()
    assert set(body) == {"status", "warn"} and all(isinstance(k, str) for k in body["warn"])
    assert TestClient(app).get("/healthz").json()["status"] == "ok"  # 컨테이너 검사는 그대로


def _job(db: Session, task: str, status: str, at: datetime) -> int:
    job_id = db.scalar(
        text(
            "INSERT INTO procrastinate_jobs (queue_name, task_name, status, args) "
            "VALUES ('default', :t, :s, '{}') RETURNING id"
        ),
        {"t": task, "s": status},
    )
    db.execute(
        text("INSERT INTO procrastinate_events (job_id, type, at) VALUES (:j, :ty, :at)"),
        {"j": job_id, "ty": status, "at": at},
    )
    return int(job_id or 0)


def test_tasks_late_failed_and_worker_stop(db: Session) -> None:
    now = datetime(2030, 1, 9, 12, 0, tzinfo=KST)  # 수요일
    db.execute(text("DELETE FROM procrastinate_workers"))
    _job(db, "sales.release", "succeeded", now - timedelta(minutes=3))
    _job(db, "progress.handoffs", "succeeded", now - timedelta(minutes=40))  # 5분마다인데 40분 전
    _job(db, "notify.purge_read", "succeeded", now - timedelta(hours=2))  # 매일 04:00 → 정상
    _job(db, "production.design_due", "succeeded", now - timedelta(days=1))
    _job(db, "production.design_due", "failed", now - timedelta(hours=3))  # 오늘 08:00 실패
    rows = {t.name: t for t in system.task_rows(db, now)}
    assert rows["sales.release"].state == "ok"
    assert (
        rows["progress.handoffs"].state == "warn" and "지났는데" in rows["progress.handoffs"].text
    )
    assert rows["notify.purge_read"].state == "ok"
    assert (
        rows["production.design_due"].state == "warn"
        and "실패" in rows["production.design_due"].text
    )
    assert rows["production.design_due"].fails == 1
    assert rows["system.cleanup"].state in ("info", "ok")

    s = system.check(db, now)
    worker = next(i for i in s.items if i.key == "worker")
    assert worker.warn and "멈췄어요" in worker.text  # 워커 응답이 없음

    # 워커가 살아 있으면 작업별 상태로
    db.execute(text("INSERT INTO procrastinate_workers (last_heartbeat) VALUES (:t)"), {"t": now})
    s = system.check(db, now)
    tasks = next(i for i in s.items if i.key == "tasks")
    assert tasks.warn and any("디자인 컨펌" in d for d in tasks.detail)


def test_release_slot_missing(db: Session) -> None:
    from app.domain.sales.models import ReleaseRun

    setting.set_value(db, setting.RELEASE_TIMES, "11:00,15:00")
    now = datetime(2030, 1, 9, 12, 0, tzinfo=KST)
    item = next(i for i in system.check(db, now).items if i.key == "release")
    assert item.warn and "11:00" in item.text
    db.add(ReleaseRun(kind="schedule", slot="2030-01-09 11:00", ran_at=now, results=[]))
    db.flush()
    item = next(i for i in system.check(db, now).items if i.key == "release")
    assert not item.warn and "11:00 확정 0" in item.text
    early = datetime(2030, 1, 9, 11, 10, tzinfo=KST)  # 15분이 아직 안 지남
    db.execute(delete(ReleaseRun).where(ReleaseRun.slot == "2030-01-09 11:00"))
    assert not next(i for i in system.check(db, early).items if i.key == "release").warn


def test_alert_once_then_again_after_clear(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(system, "admins", lambda db: [1])
    bad = system.Status(
        items=[system.Item("disk", "디스크·파일", "warn", "남은 용량 1GB (5%)", ["첨부 파일 1GB"])],
        tasks=[], worker_at=None, releases=[], backups=[], errors_today=0, numbers={}, version={},
    )  # fmt: skip
    good = system.Status(
        items=[system.Item("disk", "디스크·파일", "ok", "남은 용량 50GB (60%)")],
        tasks=[], worker_at=None, releases=[], backups=[], errors_today=0, numbers={}, version={},
    )  # fmt: skip
    db.execute(delete(system.SystemAlert))
    assert system.raise_alerts(db, bad) == 1
    assert system.raise_alerts(db, bad) == 0  # 계속 주의면 다시 안 보냄
    n = db.scalar(
        select(Notification)
        .where(Notification.kind == "system.warn")
        .order_by(Notification.id.desc())
    )
    assert n is not None and "디스크" in n.title and n.recipient_user_id == 1
    assert system.raise_alerts(db, good) == 0
    alert = db.get(system.SystemAlert, "disk")
    assert alert is not None and not alert.active and alert.cleared_at is not None
    assert system.raise_alerts(db, bad) == 1  # 정상으로 돌아왔다가 다시 주의면 또 알림


def test_backup_warn_only_on_prod(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    now = clock.now()
    old = system.record_backup(db, "backup", "db_old", 10_000_000)
    old.occurred_at = now - timedelta(hours=30)
    cp = system.record_backup(db, "copy", "db_old", 10_000_000, place="개발 PC")
    cp.occurred_at = now - timedelta(hours=30)
    db.flush()
    item = next(i for i in system.check(db, now).items if i.key == "backup")
    assert item.state == "info"  # 개발·테스트 서버는 백업하지 않음
    monkeypatch.setattr(
        system,
        "get_settings",
        lambda: SimpleNamespace(env="prod", file_root=__import__("pathlib").Path(".")),
    )
    item = next(i for i in system.check(db, now).items if i.key == "backup")
    assert item.warn and "26시간" in item.text and any("개발 PC" in d for d in item.detail)
    system.record_backup(db, "backup", "db_new", 12_000_000)
    db.flush()
    item = next(i for i in system.check(db, now).items if i.key == "backup")
    assert not item.warn  # 복사는 72시간까지 괜찮음


def test_cleanup_keeps_audit(db: Session) -> None:
    now = clock.now()
    # make_user(커밋)를 쓰면 끝날 때 지우는 쪽이 이 트랜잭션의 세션 줄에 막힌다
    u = create_user(db, f"cleanup-{now.timestamp()}", "정리 테스트", "test-password-1")
    old_err = ErrorLog(
        source="erp", fingerprint="x", exc_type="T", occurred_at=now - timedelta(days=400)
    )
    new_err = ErrorLog(
        source="erp", fingerprint="x", exc_type="T", occurred_at=now - timedelta(days=1)
    )
    db.add_all([old_err, new_err])
    base = {"user_id": u.id, "app": "erp", "csrf_token": "c", "last_seen_at": now}
    old_s = UserSession(token_hash=f"old-{u.id}", expires_at=now - timedelta(days=60), **base)
    live_s = UserSession(token_hash=f"live-{u.id}", expires_at=now + timedelta(days=1), **base)
    db.add_all([old_s, live_s])
    old_job = _job(db, "ping", "succeeded", now - timedelta(days=60))
    new_job = _job(db, "ping", "succeeded", now - timedelta(days=1))
    todo = db.scalar(
        text(
            "INSERT INTO procrastinate_jobs (queue_name, task_name, status, args) "
            "VALUES ('default', 'ping', 'todo', '{}') RETURNING id"
        )
    )
    audit.record(db, "update", "setting", None, summary="정리 테스트")
    db.flush()
    audit_rows = db.scalar(select(text("count(*)")).select_from(audit.AuditLog))
    out = system.cleanup(db, now)
    assert out["errors"] >= 1 and out["sessions"] >= 1 and out["jobs"] >= 1
    assert db.get(ErrorLog, old_err.id) is None and db.get(ErrorLog, new_err.id) is not None
    db.expire_all()
    assert db.get(UserSession, old_s.id) is None and db.get(UserSession, live_s.id) is not None
    left = set(db.scalars(text("SELECT id FROM procrastinate_jobs")))
    assert old_job not in left and new_job in left and todo in left
    assert db.scalar(select(text("count(*)")).select_from(audit.AuditLog)) == audit_rows


def test_worker_uses_task_table() -> None:
    import app.worker as worker

    crons = {t.task.name: t.cron for t in worker.app.periodic_registry.periodic_tasks.values()}
    assert crons == {name: t.cron for name, t in system.TASKS.items()}


def test_version_and_bytes() -> None:
    v = system.version()
    assert v["commit"] and v["started"] and v["env"]
    assert system.human_bytes(1536) == "1.5KB" and system.human_bytes(None) == "—"
    assert (
        system.cron_text("*/5 * * * *") == "5분마다"
        and system.cron_text("30 4 * * *") == "매일 04:30"
    )
    assert (
        system.cron_text("* * * * *") == "1분마다" and system.cron_text("0 8 * * 1") == "0 8 * * 1"
    )
    assert errorlog.parse_number("e12") == 12 and errorlog.parse_number("E1x") is None
