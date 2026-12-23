"""시스템 관리 › 접속 현황, 로그아웃시키기, 잠금 풀기 (12/23 묶음 4)."""

import json
from collections.abc import Callable
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit, clock
from app.core.auth.admin import device_of
from app.core.auth.models import AppUser, UserSession
from app.web.erp.main import app
from tests.service.test_auth import csrf_of, login
from tests.service.test_masterdata_web import client, login_as, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db
PHONE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1"
)
PC = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0 Safari/537.36"
)


def test_device_names() -> None:
    assert device_of(PHONE) == "iPhone · Safari"
    assert device_of(PC) == "Windows · Chrome"
    assert device_of(PC + " Edg/131.0") == "Windows · Edge"
    assert device_of(PC + " Whale/4.0") == "Windows · Whale"
    assert device_of(None) == "알 수 없음"


def _sessions_of(db: Session, user: AppUser) -> list[UserSession]:
    return list(db.scalars(select(UserSession).where(UserSession.user_id == user.id)))


def test_list_and_logout_one(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    other = make_user(roles=("sales",))
    phone = TestClient(app, headers={"User-Agent": PHONE})
    login(phone, other)
    page = ok(client, "/admin/sessions")
    assert other.login in page and "iPhone · Safari" in page and "지금 이 화면" in page
    assert "ERP·포털" in page
    (sess,) = _sessions_of(db, other)
    # 다른 사람 화면 하나만 로그아웃
    r = client.post(f"/admin/sessions/{sess.id}/logout", follow_redirects=False)
    assert r.status_code == 303 and "logged_out" in r.headers["location"]
    db.refresh(sess)
    assert sess.revoked_at is not None
    log = db.scalar(
        select(audit.AuditLog).where(
            audit.AuditLog.action == "logout_forced", audit.AuditLog.entity_id == other.id
        )
    )
    assert log is not None and other.login in (log.summary or "")


def test_own_screen_cannot_be_logged_out(client: TestClient, db: Session) -> None:  # noqa: F811
    page = ok(client, "/me")
    assert page
    # 지금 화면의 세션 = 가장 최근에 만든 세션 중 내 것
    me = db.scalar(
        select(UserSession).where(UserSession.revoked_at.is_(None)).order_by(UserSession.id.desc())
    )
    assert me is not None
    r = client.post(f"/admin/sessions/{me.id}/logout", headers={"HX-Request": "true"})
    assert (
        r.status_code == 422
        and "지금 쓰는 화면" in json.loads(r.headers["HX-Trigger"])["toast"]["message"]
    )


def test_logout_everywhere_and_unlock(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    other = make_user(roles=("sales",))
    for ua in (PHONE, PC):
        login(TestClient(app, headers={"User-Agent": ua}), other)
    # 로그인은 테스트 트랜잭션(db) 안에서 됐으므로 잠금도 같은 트랜잭션에서 건다
    u = db.get(AppUser, other.id)
    assert u is not None
    u.locked_until, u.failed_login_count = clock.now() + timedelta(minutes=10), 0
    db.flush()
    detail = ok(client, f"/admin/users/{other.id}")
    assert "잠금 풀기" in detail and "모두 로그아웃" in detail and "iPhone · Safari" in detail
    assert "잠긴 계정" in ok(client, "/admin/sessions")

    r = client.post(f"/admin/users/{other.id}/logout", follow_redirects=False)
    assert r.status_code == 303
    assert all(s.revoked_at is not None for s in _sessions_of(db, other))

    r = client.post(
        f"/admin/users/{other.id}/unlock", data={"back": "sessions"}, follow_redirects=False
    )
    assert r.status_code == 303 and r.headers["location"].startswith("/admin/sessions")
    u = db.get(AppUser, other.id)
    assert u is not None
    db.refresh(u)
    assert u.locked_until is None and u.failed_login_count == 0
    actions = set(
        db.scalars(select(audit.AuditLog.action).where(audit.AuditLog.entity_id == other.id))
    )
    assert {"logout_all", "unlock"} <= actions


def test_portal_admin_sees_portal_only(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    inside = make_user(roles=("sales",))
    login(TestClient(app), inside)
    pa = login_as(("portal_admin",), make_user)
    page = pa.get("/admin/sessions").text
    assert inside.login not in page and "ERP·포털" not in page
    (sess,) = _sessions_of(db, inside)
    assert pa.post(f"/admin/sessions/{sess.id}/logout").status_code == 403
    assert pa.post(f"/admin/users/{inside.id}/unlock").status_code == 403
    assert login_as(("sales",), make_user).get("/admin/sessions").status_code == 403
    csrf_of(page)  # 화면은 정상
