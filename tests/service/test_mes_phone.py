"""휴대폰 현장 입력: 작업지시서 QR, 담당 공정 먼저, 첫 화면.

plan/old/모바일·포털 반응형 검토.md 2단계 (12/21)."""

import re
from collections.abc import Callable
from html import unescape

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.auth.models import AppUser
from app.web.erp.main import app
from app.web.shared.barcode import qr_svg
from tests.service.test_auth import login
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처
from tests.service.test_mes_web import _job, _wo, m5  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db

IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 19_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148"
TABLET = "Mozilla/5.0 (Linux; Android 16; SM-X610) AppleWebKit/537.36 Chrome/140.0 Safari/537.36"


def _landing(user: AppUser, ua: str, next_: str = "/") -> str:
    c = TestClient(app, headers={"user-agent": ua})
    return login(c, user, next_=next_).headers["location"]


def test_floor_phone_lands_on_results(make_user: Callable[..., AppUser]) -> None:
    floor, sales = make_user(roles=("floor",)), make_user(roles=("sales",))
    assert _landing(floor, IPHONE) == "/mes"
    assert _landing(floor, TABLET) == "/progress"  # 휴대폰만
    assert _landing(sales, IPHONE) == "/progress"  # 현장 역할만
    # QR로 들어와 로그인하면 그 작업지시로 이어진다
    qr = "/mes?code=SO-1-J01-010"
    assert _landing(floor, IPHONE, qr) == qr


def test_floor_phone_opening_address_goes_to_results(make_user: Callable[..., AppUser]) -> None:
    c = TestClient(app, headers={"user-agent": IPHONE})
    login(c, make_user(roles=("floor",)))
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/mes"
    # 화면 안에서 로고를 누르면 진행 현황 (12/21 통합 현황은 메뉴에서 뺌)
    r = c.get("/", headers={"referer": "http://testserver/progress"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/progress"


def test_qr_link_survives_login() -> None:
    r = TestClient(app).get("/mes?code=SO-1-J01-010", follow_redirects=False)
    assert r.headers["location"] == "/login?next=/mes%3Fcode%3DSO-1-J01-010"
    page = unescape(TestClient(app).get(r.headers["location"]).text)
    assert 'name="next" value="/mes?code=SO-1-J01-010"' in page


def test_work_order_sheet_has_qr_for_inhouse(m5: TestClient, db: Session) -> None:  # noqa: F811
    job = _job(db)
    page = ok(m5, f"/production/jobs/{job.id}/print")
    inhouse = [w for w in job.work_orders if not w.is_outsourced]
    assert page.count('class="qr"') == len(inhouse) < len(job.work_orders)  # 외주 공정은 포털에서
    code = inhouse[0].code
    assert str(qr_svg(f"http://testserver/mes?code={code}", f"{code} 실적 화면")) in page
    assert 'class="barcode"' in page  # 스캐너용은 그대로
    # 바코드 폭을 CSS로 줄이면 오른쪽이 잘려 스캔이 안 된다 (12/21에 고친 오류)
    assert not re.search(r"\.bc-(job|wo) svg[^}]*width", page)


def test_own_processes_first(m5: TestClient, db: Session) -> None:  # noqa: F811
    job = _job(db)
    user = db.query(AppUser).order_by(AppUser.id.desc()).first()
    assert user is not None
    _wo(job, "OP00").status = "done"
    printing = _wo(job, "OP01")
    db.flush()
    assert printing.code in ok(m5, "/mes") and "내 담당 공정" not in ok(m5, "/mes")
    user.process_codes = "OP05"
    db.flush()
    page = ok(m5, "/mes")
    assert printing.code not in page and "담당 공정에는 지금 할 작업이 없어요" in page
    assert printing.code in ok(m5, "/mes?view=all")
    user.process_codes = "OP01, OP05"
    db.flush()
    page = ok(m5, "/mes")
    assert printing.code in page and "내 담당 공정 1" in page
    assert job.order.customer.name in page
