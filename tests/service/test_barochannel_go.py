"""바로채널 바로가기 /go/barochannel (12/22): ERP·포털 공용."""

from collections.abc import Callable
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core.auth.models import AppUser
from app.core.config import Settings
from app.core.db import SessionLocal
from app.web.erp.main import app as erp_app
from app.web.portal.main import app as portal_app
from app.web.shared import go_routes, templating
from tests.service.test_auth import login

pytestmark = pytest.mark.db


@pytest.fixture
def sso_on(monkeypatch: pytest.MonkeyPatch) -> None:
    on = Settings(
        barochannel_web_url="https://baro.example", barochannel_sso_secret=SecretStr("k" * 64)
    )
    monkeypatch.setattr(go_routes, "get_settings", lambda: on)
    monkeypatch.setattr(templating, "get_settings", lambda: on)


def signed_in(app, user: AppUser, email: str | None, baro: bool = True) -> TestClient:
    with SessionLocal.begin() as s:
        u = s.get_one(AppUser, user.id)
        u.email = email
        u.barochannel_use = baro
    client = TestClient(app)
    assert login(client, user).status_code == 303
    return client


@pytest.mark.parametrize("partner", [False, True])
def test_go_redirects_with_signed_link(
    make_user: Callable[..., AppUser], sso_on: None, partner: bool
) -> None:
    app = portal_app if partner else erp_app
    client = signed_in(app, make_user(partner=partner), "me@goodpack.test")
    assert 'href="/go/barochannel"' in client.get("/me").text  # 위쪽 바에 보인다
    r = client.get("/go/barochannel?next=//evil.com", follow_redirects=False)
    assert r.status_code == 302 and r.headers["cache-control"] == "no-store"
    loc = urlsplit(r.headers["location"])
    assert loc.netloc == "baro.example" and loc.path == "/sso/erp"
    q = parse_qs(loc.query, keep_blank_values=True)
    assert q["email"] == ["me@goodpack.test"] and q["next"] == [""]


def test_go_without_email(make_user: Callable[..., AppUser], sso_on: None) -> None:
    client = signed_in(erp_app, make_user(), None)
    r = client.get("/go/barochannel", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/me?msg=baro_no_email"


def test_go_off_without_settings(
    make_user: Callable[..., AppUser], monkeypatch: pytest.MonkeyPatch
) -> None:
    off = Settings(barochannel_web_url=None, barochannel_sso_secret=None)
    monkeypatch.setattr(go_routes, "get_settings", lambda: off)
    monkeypatch.setattr(templating, "get_settings", lambda: off)
    client = signed_in(erp_app, make_user(), "me@goodpack.test")
    assert 'href="/go/barochannel"' not in client.get("/me").text
    assert client.get("/go/barochannel", follow_redirects=False).status_code == 404


def test_go_requires_login() -> None:
    r = TestClient(erp_app).get("/go/barochannel", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


def test_partner_needs_barochannel_use(make_user: Callable[..., AppUser], sso_on: None) -> None:
    """협력사는 계정의 바로채널 사용 여부로 (12/23): 꺼져 있으면 바로가기 없음·404."""
    client = signed_in(portal_app, make_user(partner=True), "me@goodpack.test", baro=False)
    assert 'href="/go/barochannel"' not in client.get("/me").text
    assert client.get("/go/barochannel", follow_redirects=False).status_code == 404


def test_internal_ignores_barochannel_use(make_user: Callable[..., AppUser], sso_on: None) -> None:
    client = signed_in(erp_app, make_user(), "me@goodpack.test", baro=False)
    assert 'href="/go/barochannel"' in client.get("/me").text
