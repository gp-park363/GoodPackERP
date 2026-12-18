import re
from collections.abc import Callable
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from app.core import setting
from app.core.auth.models import AppUser, UserSession
from app.core.db import SessionLocal
from app.web.erp.main import app as erp_app
from app.web.portal.main import app as portal_app
from tests.service.conftest import PASSWORD

pytestmark = pytest.mark.db


def login(client: TestClient, user: AppUser, password: str = PASSWORD, next_: str = "/"):
    return client.post(
        "/login",
        data={"login": user.login, "password": password, "next": next_},
        follow_redirects=False,
    )


def csrf_of(html: str) -> str:
    m = re.search(r'"X-CSRF-Token": "([^"]+)"', html)
    assert m, "화면에 CSRF 토큰이 없어요"
    return m.group(1)


def test_login_logout_flow(make_user: Callable[..., AppUser]) -> None:
    user = make_user(roles=("sysadmin",))
    client = TestClient(erp_app)
    r = login(client, user, next_="/admin/settings")
    assert r.status_code == 303 and r.headers["location"] == "/admin/settings"
    page = client.get("/admin/settings")
    assert page.status_code == 200 and "plan.plate_lead_minutes" in page.text
    token = csrf_of(page.text)

    r = client.post("/logout", headers={"X-CSRF-Token": token}, follow_redirects=False)
    assert r.status_code == 303
    assert client.get("/", follow_redirects=False).status_code == 303


def test_wrong_password_shows_error(make_user: Callable[..., AppUser]) -> None:
    user = make_user()
    r = login(TestClient(erp_app), user, password="wrong-password")
    assert r.status_code == 422 and "맞지 않아요" in r.text


def test_open_redirect_is_blocked(make_user: Callable[..., AppUser]) -> None:
    r = login(TestClient(erp_app), make_user(), next_="//evil.example")
    assert r.headers["location"] == "/progress"  # ERP 첫 화면 = 진행 현황 (12/18)
    r = login(TestClient(erp_app), make_user(), next_="/sales/orders")
    assert r.headers["location"] == "/sales/orders"  # 가려던 곳이 있으면 그곳


def test_csrf_required_for_unsafe_requests(make_user: Callable[..., AppUser]) -> None:
    client = TestClient(erp_app)
    login(client, make_user())
    assert client.post("/demo/toast").status_code == 403
    token = csrf_of(client.get("/").text)
    r = client.post("/demo/toast", headers={"X-CSRF-Token": token, "HX-Request": "true"})
    assert r.status_code == 200 and "toast" in r.headers["HX-Trigger"]


def test_cross_origin_post_is_rejected(make_user: Callable[..., AppUser]) -> None:
    user = make_user()
    r = TestClient(erp_app).post(
        "/login",
        data={"login": user.login, "password": PASSWORD},
        headers={"Origin": "https://evil.example"},
    )
    assert r.status_code == 403


def test_permission_required(make_user: Callable[..., AppUser]) -> None:
    client = TestClient(erp_app)
    login(client, make_user(roles=("sales",)))  # 영업 역할: 아직 권한 없음 (M6 확정)
    r = client.get("/admin/settings")
    assert r.status_code == 403
    assert "운영 설정" not in client.get("/").text  # 메뉴도 숨김


def test_business_error_toast(make_user: Callable[..., AppUser]) -> None:
    client = TestClient(erp_app)
    login(client, make_user())
    token = csrf_of(client.get("/").text)
    r = client.post("/demo/error", headers={"X-CSRF-Token": token, "HX-Request": "true"})
    assert r.status_code == 422 and r.headers["HX-Reswap"] == "none"


def test_partner_cannot_use_erp_and_internal_cannot_use_portal(
    make_user: Callable[..., AppUser],
) -> None:
    partner = make_user(roles=("partner_admin",), partner=True)
    internal = make_user(roles=("sysadmin",))
    assert login(TestClient(erp_app), partner).status_code == 422
    assert login(TestClient(portal_app), internal).status_code == 422
    portal = TestClient(portal_app)
    assert login(portal, partner).status_code == 303
    assert "오늘 할 일" in portal.get("/").text
    # 포털에는 내부 ERP 라우터가 없다 (개발 계획 3.1)
    assert portal.get("/admin/settings").status_code == 404


def test_erp_session_cookie_is_not_valid_on_portal(make_user: Callable[..., AppUser]) -> None:
    erp = TestClient(erp_app)
    login(erp, make_user(roles=("sysadmin",)))
    portal = TestClient(portal_app, cookies={"gp_portal_session": erp.cookies["gp_erp_session"]})
    assert portal.get("/", follow_redirects=False).status_code == 303


def test_portal_lockout_after_failures(make_user: Callable[..., AppUser]) -> None:
    partner = make_user(partner=True)
    client = TestClient(portal_app)
    with SessionLocal() as s:
        limit = setting.get(s, setting.PORTAL_LOGIN_MAX_FAILURES)
    for _ in range(limit):
        login(client, partner, password="wrong-password")
    r = login(client, partner)  # 맞는 비밀번호여도 잠김
    assert r.status_code == 422 and "잠겼어요" in r.text


def test_erp_lockout_after_failures(make_user: Callable[..., AppUser]) -> None:
    user = make_user()
    client = TestClient(erp_app)
    with SessionLocal() as s:
        limit = setting.get(s, setting.ERP_LOGIN_MAX_FAILURES)
    for _ in range(limit):
        login(client, user, password="wrong-password")
    r = login(client, user)  # 맞는 비밀번호여도 잠김 (외부·모바일 접속)
    assert r.status_code == 422 and "잠겼어요" in r.text


def test_idle_session_expires(make_user: Callable[..., AppUser]) -> None:
    user = make_user()
    client = TestClient(erp_app)
    login(client, user)
    with SessionLocal.begin() as s:
        s.execute(
            update(UserSession)
            .where(UserSession.user_id == user.id)
            .values(last_seen_at=UserSession.last_seen_at - timedelta(days=1))
        )
    assert client.get("/", follow_redirects=False).status_code == 303


def test_login_updates_audit_and_created_by(make_user: Callable[..., AppUser]) -> None:
    user = make_user()
    login(TestClient(erp_app), user)
    with SessionLocal() as s:
        u = s.scalar(select(AppUser).where(AppUser.id == user.id))
        assert u is not None and u.last_login_at is not None


def test_login_server_switch_link_is_plain(monkeypatch: pytest.MonkeyPatch) -> None:
    """운영↔테스트 서버 링크는 다른 출처라 hx-boost를 끈다 (켜 두면 클릭해도 안 넘어감)."""
    from app.web.erp.templating import templates

    monkeypatch.setitem(templates.env.globals, "other_server_url", "https://203.0.113.5:9443")
    html = TestClient(erp_app).get("/login").text
    link = re.search(r"<p[^>]*login-switch[^>]*>.*?</p>", html, re.S)
    assert link and 'hx-boost="false"' in link.group(0)
    assert 'href="https://203.0.113.5:9443"' in link.group(0)
