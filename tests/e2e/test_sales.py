"""E2E: 견적·디자인·수주 화면 (데모 데이터 필요: uv run goodpackerp seed-demo).

데이터는 바꾸지 않는다.
"""

import re

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.nav import open_detail, open_menu

pytestmark = pytest.mark.e2e


def test_order_tabs_show_check_and_jobs(logged_in: Page) -> None:
    page = logged_in
    open_menu(page, "영업", "수주 관리", "수주")
    panel = open_detail(page, page.get_by_role("link", name=re.compile(r"^SO-\d{8}-\d{3}$")))
    tabs = panel.locator("nav.tabs")
    tabs.locator("a[href$='tab=check']").click()
    expect(panel.locator("#tab")).to_contain_text("생산 확정 검증")
    expect(page).to_have_url(re.compile(r"tab=check"))
    tabs.locator("a[href$='tab=jobs']").click()
    expect(panel.locator("#tab")).to_contain_text("투입 시트")


def test_quote_shows_tiers(logged_in: Page) -> None:
    page = logged_in
    open_menu(page, "영업", "견적 관리", "견적")
    panel = open_detail(page, page.get_by_role("link", name=re.compile(r"^QT-\d{8}-\d{3}$")))
    tiers = panel.locator("#quote-body table", has_text="산출 단가").first
    expect(tiers).to_contain_text("견적 단가")
    panel.get_by_text("공정비 산출 근거").first.click()
    expect(panel.get_by_text("과금 수량").first).to_be_visible()


def test_quote_product_link_opens_item(logged_in: Page, base_url: str) -> None:
    """② 제품·판 구성의 제품을 누르면 품목이 패널에 열리고 '이전 화면'으로 돌아온다 (12/21)."""
    page = logged_in
    page.goto(base_url + "/sales/quotes")
    panel = open_detail(page, page.get_by_role("link", name=re.compile(r"^QT-\d{8}-\d{3}$")))
    quote = panel.locator(".panel-title").inner_text()
    panel.locator("a[href*='step=2']").first.click()
    link = panel.locator("#quote-body form table a[href^='/masterdata/items/']").first
    href = link.get_attribute("href") or ""
    link.click()
    expect(panel.locator("nav.tabs").get_by_role("link", name="구성품", exact=True)).to_be_visible()
    expect(page.locator(".v2-shell")).to_have_count(1)
    expect(page).to_have_url(base_url + href)
    panel.locator("[data-ui-panel-back]").click()
    expect(panel.locator(".panel-title")).to_have_text(quote)
    expect(panel.locator("#quote-body")).to_be_visible()

    # 전체 화면 견적에서는 오른쪽 패널로
    quote_url = page.url.split("?")[0] + "?step=2"
    page.goto(base_url + "/sales/quotes")  # 같은 주소로 가면 새로고침이라 앞 패널 기록이 남는다
    page.goto(quote_url)
    page.locator("#quote-body form table a[href^='/masterdata/items/']").first.click()
    expect(panel.locator(".panel-title")).to_be_visible()
    panel.locator(".panel-foot").get_by_role("button", name="닫기").click()
    expect(panel).to_be_hidden()
    expect(page).to_have_url(quote_url)
