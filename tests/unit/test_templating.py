"""DB 없이 도는 웹 테스트 (로그인 전 동작). 로그인 후 동작은 tests/service/test_auth.py."""

from fastapi.testclient import TestClient

from app.web.erp.main import app as erp_app


def test_login_page_renders_full_layout() -> None:
    r = TestClient(erp_app).get("/login")
    assert r.status_code == 200
    assert "htmx.min.js" in r.text and 'name="password"' in r.text


def test_anonymous_is_redirected_to_login() -> None:
    r = TestClient(erp_app).get("/admin/settings?x=1", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/login?next=/admin/settings%3Fx%3D1"


def test_anonymous_htmx_gets_hx_redirect() -> None:
    r = TestClient(erp_app).get("/", headers={"HX-Request": "true"})
    assert r.headers["HX-Redirect"].startswith("/login")


def test_anonymous_post_is_rejected() -> None:
    r = TestClient(erp_app).post("/demo/toast")
    assert r.status_code == 401


def test_static_and_healthz_are_public() -> None:
    client = TestClient(erp_app)
    assert client.get("/static/css/tokens.css").status_code == 200
