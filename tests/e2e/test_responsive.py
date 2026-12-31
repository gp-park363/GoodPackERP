"""좁은 화면 (plan/old/모바일·포털 반응형 검토.md, 12/21).

어떤 폭에서도 화면이 옆으로 밀리지 않는다.

넓은 표는 카드 안에서만 민다. 포털은 포털 서버(GP_E2E_PORTAL_URL, 기본 8200)가 켜져 있을 때만."""

import os
import urllib.error
import urllib.request

import pytest
from playwright.sync_api import Page, expect
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.core.auth.models import AppUser
from app.core.auth.service import create_user
from app.domain.masterdata.models import Partner
from tests.e2e.conftest import E2E_DB, E2E_PASSWORD

pytestmark = pytest.mark.e2e

PORTAL = os.environ.get("GP_E2E_PORTAL_URL", "http://127.0.0.1:8200")
PORTAL_LOGIN = "e2e-partner"
WIDTHS = (390, 820, 1440)
ERP_PAGES = (
    "/progress", "/", "/todo", "/notifications?show=all", "/search?q=a", "/me",
    "/mes", "/mes/wip", "/mes/moves", "/production/plates", "/production/assign",
    "/production/jobs", "/production/plan", "/production/work-orders", "/production/changes",
    "/sales/quotes", "/sales/orders", "/sales/requests", "/sales/designs", "/sales/release",
    "/design/register", "/design/print", "/outsource/orders", "/inventory", "/stock",
    "/shipping", "/shipping/shipments", "/purchase/sheets", "/purchase/sheets/receiving",
    "/purchase/subs/stock", "/costing/jobs", "/costing/settlements", "/costing/close",
    "/masterdata", "/masterdata/items?category=F", "/masterdata/customers",
    "/masterdata/process-rates", "/masterdata/layouts", "/admin/users", "/admin/settings",
)  # fmt: skip
PORTAL_PAGES = (
    "/",
    "/po",
    "/os",
    "/settlements",
    "/notifications",
    "/me",
)  # 디자인은 고객 디자인팀만


def overflowing(page: Page, base: str, paths: tuple[str, ...]) -> list[str]:
    """옆으로 밀리는 화면 (주소·폭·문서 폭)."""
    out = []
    for path in paths:
        page.set_viewport_size({"width": WIDTHS[0], "height": 844})
        res = page.goto(base + path)
        assert res is not None and res.ok, path
        page.wait_for_load_state("networkidle")  # 지표는 나중에 불러온다
        for width in WIDTHS:
            page.set_viewport_size({"width": width, "height": 844})
            doc = page.evaluate("document.documentElement.scrollWidth")
            if doc > width:
                out.append(f"{path} {width}px → {doc}px")
    return out


def test_erp_fits_every_width(logged_in: Page, base_url: str) -> None:
    assert overflowing(logged_in, base_url, ERP_PAGES) == []


def test_phone_menus(logged_in: Page, base_url: str) -> None:
    """휴대폰: 아래쪽 메뉴로 옮기고, '전체'로 왼쪽 메뉴를 연다. 넓은 화면에는 아래쪽 메뉴가 없다."""
    page = logged_in
    bottom = page.get_by_role("navigation", name="빠른 메뉴")
    expect(bottom).to_be_hidden()
    page.set_viewport_size({"width": 390, "height": 844})
    menu = page.locator(".v2-nav")
    expect(menu).to_be_hidden()
    bottom.get_by_role("link", name="실적 입력").click()
    page.wait_for_url(base_url + "/mes")
    expect(bottom.get_by_role("link", name="실적 입력")).to_have_attribute("aria-current", "page")
    bottom.get_by_role("button", name="전체").click()
    expect(menu).to_be_visible()
    page.locator(".v2-nav-scrim").click(position={"x": 380, "y": 400})
    expect(menu).to_be_hidden()
    bottom.get_by_role("button", name="전체").click()
    menu.get_by_role("link", name="출하").click()
    page.wait_for_url(base_url + "/shipping")
    expect(menu).to_be_hidden()


# 휴대폰에서 눌러 바꿀 수 있는 것: 현장 입력(실적·Split·반입·출력)·승인·메모·내 정보 (on-phone)
EDITABLE = """() => [...document.querySelectorAll(
  '.v2-main :is(button, input, select, textarea), .v2-main a.btn[href*="/new"]')]
  .filter((e) => e.checkVisibility() && getComputedStyle(e).pointerEvents !== 'none')
  .filter((e) => {
    const form = e.form || e.closest('form');
    if (e.matches('a')) return true;
    if (e.matches('.qs-view')) return false;  // 견적: 안 바꿔 보기·계산 근거 (보기만)
    const post = form && (form.method === 'post' || form.hasAttribute('hx-post'));
    if (e.matches('[hx-post]') || post)
      return !(form && form.matches('.on-phone'));
    return false;
  })
  .map((e) => e.name || e.textContent.trim())"""


def test_phone_is_view_only(logged_in: Page, base_url: str) -> None:
    """4단계: 휴대폰에서는 승인·현장 입력·메모 말고는 고치는 버튼·칸이 보이지 않는다."""
    page = logged_in
    page.set_viewport_size({"width": 390, "height": 844})
    details = []
    for path in (
        "/sales/orders?status=all", "/production/jobs?view=all", "/outsource/orders?view=all",
        "/shipping/shipments?view=all", "/sales/quotes", "/masterdata/layouts",
        "/masterdata/items?category=F", "/purchase/sheets?view=all", "/progress",
    ):  # fmt: skip
        page.goto(base_url + path)
        base = path.split("?")[0]
        link = page.locator(f"#content td a[href^='{base}/']:not([href$='/new'])")
        if link.count():
            details.append(link.first.get_attribute("href") or "")
    found = []
    for path in (*ERP_PAGES, *details):
        page.goto(base_url + path)
        if left := page.evaluate(EDITABLE):
            found.append(f"{path}: {left}")
    assert found == []


def test_phone_cards(logged_in: Page, base_url: str) -> None:
    """목록은 카드로: 칸 이름이 붙고, 카드 아무 데나 누르면 상세가 열린다. PC용 화면에는 안내."""
    page = logged_in
    note = page.locator(".v2-main .phone-note")
    page.goto(base_url + "/production/plan")
    expect(note).to_be_hidden()  # 넓은 화면에는 안내가 없다
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(base_url + "/sales/orders?status=all")
    card = page.locator("#results .table-cards tbody tr").first
    if card.count():
        cell = card.locator("td[data-label='고객']")
        cell.click(force=True)  # 카드 전체를 제목 링크가 덮고 있다
        expect(page.locator("#gp-panel .panel-title")).to_be_visible()
    page.goto(base_url + "/production/plan")
    expect(note).to_contain_text("PC에서 작업하세요")


@pytest.fixture
def portal(page: Page) -> Page:
    try:
        urllib.request.urlopen(PORTAL + "/healthz", timeout=2)
    except urllib.error.URLError, OSError:
        pytest.skip(f"포털 서버가 꺼져 있음 ({PORTAL})")
    engine = create_engine(E2E_DB)
    with Session(engine) as s, s.begin():
        user = s.scalar(select(AppUser).where(AppUser.login == PORTAL_LOGIN))
        if user is not None:  # 다른 시험(사용자 관리)이 꺼 두었을 수 있다
            user.is_active = True
            user.locked_until = None
            user.failed_login_count = 0
        else:
            partner_id = s.scalar(select(Partner.id).order_by(Partner.id).limit(1))
            if partner_id is None:
                pytest.skip("협력사가 없음")
            create_user(
                s, PORTAL_LOGIN, "E2E 협력사", E2E_PASSWORD, kind="partner",
                partner_id=partner_id, roles=("partner_admin",),
            )  # fmt: skip
    engine.dispose()
    page.goto(PORTAL + "/login")
    page.get_by_label("아이디").fill(PORTAL_LOGIN)
    page.get_by_label("비밀번호").fill(E2E_PASSWORD)
    page.get_by_role("button", name="로그인").click()
    page.wait_for_url(PORTAL + "/")
    return page


def test_portal_fits_every_width(portal: Page) -> None:
    assert overflowing(portal, PORTAL, PORTAL_PAGES) == []
    # 상세: 목록마다 첫 건
    details = []
    for path in ("/po?view=all", "/os?view=all", "/settlements"):
        portal.goto(PORTAL + path)
        link = portal.locator(f"main a[href^='{path.split('?')[0]}/']")
        if link.count():
            details.append(link.first.get_attribute("href") or "")
    assert overflowing(portal, PORTAL, tuple(details)) == []
    portal.set_viewport_size({"width": 1440, "height": 900})
    box = portal.locator("#content").bounding_box()
    assert box is not None and box["width"] == 1080  # PC에서는 넓게
