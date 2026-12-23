"""내 정보 (12/21): 본인 연락처·비밀번호, ERP·포털 공용."""

from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core import setting
from app.core.auth import admin as svc
from app.core.auth.models import AppUser
from app.core.context import Actor, acting_as
from app.core.db import SessionLocal
from app.web.erp.main import app as erp_app
from app.web.portal.main import app as portal_app
from tests.service.conftest import PASSWORD
from tests.service.test_auth import csrf_of, login

pytestmark = pytest.mark.db
NEW = "brand-new-pass-1"


def signed_in(app, user: AppUser) -> TestClient:
    client = TestClient(app)
    assert login(client, user).status_code == 303
    client.headers["X-CSRF-Token"] = csrf_of(client.get("/me").text)
    return client


def change(client: TestClient, current: str = PASSWORD, new: str = NEW, confirm: str = NEW):
    return client.post(
        "/me/password",
        data={"current": current, "password": new, "confirm": confirm},
        follow_redirects=False,
    )


@pytest.mark.parametrize("partner", [False, True])
def test_change_password(make_user: Callable[..., AppUser], partner: bool) -> None:
    app = portal_app if partner else erp_app
    user = make_user(partner=partner)  # 역할이 없어도 본인 정보는 바꿀 수 있다
    here, other = signed_in(app, user), signed_in(app, user)
    r = change(here)
    assert r.status_code == 303 and r.headers["location"] == "/me?msg=password_changed"
    assert here.get("/me", follow_redirects=False).status_code == 200  # 지금 화면은 유지
    assert other.get("/me", follow_redirects=False).status_code == 303  # 다른 기기는 끊김
    assert login(TestClient(app), user).status_code == 422
    assert login(TestClient(app), user, password=NEW).status_code == 303


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({"current": "wrong-password"}, "현재 비밀번호가 맞지 않아요"),
        ({"confirm": "different-pass"}, "서로 달라요"),
        ({"new": "short", "confirm": "short"}, "8자 이상"),
        ({"new": PASSWORD, "confirm": PASSWORD}, "지금과 다른"),
    ],
)
def test_change_password_rejected(
    make_user: Callable[..., AppUser], args: dict[str, str], message: str
) -> None:
    user = make_user()
    r = change(signed_in(erp_app, user), **args)
    assert r.status_code == 422 and message in r.text
    assert login(TestClient(erp_app), user).status_code == 303  # 그대로


def test_wrong_current_password_locks(make_user: Callable[..., AppUser]) -> None:
    user = make_user()
    client = signed_in(erp_app, user)
    with SessionLocal() as s:
        limit = setting.get(s, setting.ERP_LOGIN_MAX_FAILURES)
    for _ in range(limit):
        change(client, current="wrong-password")
    r = change(client)  # 맞는 비밀번호여도 잠김
    assert r.status_code == 422 and "잠겼어요" in r.text


def test_contact_only(make_user: Callable[..., AppUser]) -> None:
    user = make_user()
    client = signed_in(erp_app, user)
    r = client.post(
        "/me",
        data={"phone": " 010-1234-5678 ", "email": "a@b.co", "name": "몰래", "employee_no": "X1"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as s:
        u = s.get_one(AppUser, user.id)
        assert (u.phone, u.email) == ("010-1234-5678", "a@b.co")
        assert (u.name, u.employee_no) == ("테스트 사용자", None)  # 본인이 못 바꾸는 값
    r = client.post("/me", data={"phone": "010", "email": "잘못"})
    assert r.status_code == 422 and "이메일 주소를" in r.text and 'value="010"' in r.text


def test_me_requires_login() -> None:
    r = TestClient(erp_app).get("/me", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


@pytest.mark.parametrize("partner", [False, True])
def test_first_login_must_change(make_user: Callable[..., AppUser], partner: bool) -> None:
    """관리자가 정해 준 비밀번호로는 비밀번호 변경 화면만 쓴다 (12/21)."""
    app, landing = (portal_app, "/") if partner else (erp_app, "/progress")
    user = make_user(partner=partner)
    with SessionLocal.begin() as s:
        svc.reset_password(s, s.get_one(AppUser, user.id), "given-pass-1")
    client = TestClient(app)
    assert login(client, user, password="given-pass-1").status_code == 303

    r = client.get(landing, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/me"
    r = client.get(landing, headers={"HX-Request": "true"})
    assert r.headers["HX-Redirect"] == "/me"
    page = client.get("/me").text
    assert "담당자가 정해 준 비밀번호" in page and 'name="phone"' not in page
    client.headers["X-CSRF-Token"] = csrf_of(page)
    assert client.post("/anything").status_code == 403

    r = change(client, current="given-pass-1", new="given-pass-1", confirm="given-pass-1")
    assert r.status_code == 422  # 받은 비밀번호를 그대로 쓸 수 없다
    assert client.get(landing, follow_redirects=False).status_code == 303
    r = change(client, current="given-pass-1")
    assert r.status_code == 303 and r.headers["location"] == f"{landing}?msg=password_changed"
    assert client.get(landing, follow_redirects=False).status_code == 200


def test_who_must_change(db: Session) -> None:
    u = svc.add_user(db, "me-first", "새 사람", PASSWORD)
    assert u.must_change_password
    u.must_change_password = False
    with acting_as(Actor(user_id=u.id)):  # 관리자가 자기 비밀번호를 바꾼 경우
        svc.reset_password(db, u, NEW)
    assert not u.must_change_password
    svc.reset_password(db, u, PASSWORD)
    assert u.must_change_password


def test_portal_dark_mode(make_user: Callable[..., AppUser]) -> None:
    """포털 다크 모드 (12/23): 달·해 버튼, 쿠키 gp-theme=dark면 html에 portal-dark."""
    client = signed_in(portal_app, make_user(partner=True))
    page = client.get("/me").text
    assert "data-portal-theme" in page and "portal-dark.css" in page
    assert 'class="portal-dark"' not in page
    client.cookies.set("gp-theme", "dark")
    assert '<html lang="ko" class="portal-dark">' in client.get("/me").text
