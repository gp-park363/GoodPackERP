"""E2E: 견적·디자인·고객 발주 화면 (데모 데이터 필요: uv run goodpackerp seed-demo).

데이터는 바꾸지 않는다.
"""

import re

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.nav import open_detail, open_menu

pytestmark = pytest.mark.e2e


def test_order_tabs_show_check_and_jobs(logged_in: Page) -> None:
    page = logged_in
    open_menu(page, "영업", "발주 관리", "발주 업무")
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
    panel.locator("details[id^='line-'] > summary").first.click()  # 제품마다 원가·산출 근거 (12/26)
    panel.get_by_text("공정비 산출 근거").first.click()
    expect(panel.get_by_text("과금 수량").first).to_be_visible()


def test_quote_product_link_opens_item(logged_in: Page, base_url: str) -> None:
    """② 판·제품의 제품을 누르면 품목이 패널에 열리고 '이전 화면'으로 돌아온다 (12/21)."""
    page = logged_in
    page.goto(base_url + "/sales/quotes")
    panel = open_detail(page, page.get_by_role("link", name=re.compile(r"^QT-\d{8}-\d{3}$")))
    quote = panel.locator(".panel-title").inner_text()
    panel.locator("a[href*='step=2']").first.click()
    link = panel.locator("#quote-body table a[href^='/masterdata/items/']").first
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
    page.locator("#quote-body table a[href^='/masterdata/items/']").first.click()
    expect(panel.locator(".panel-title")).to_be_visible()
    panel.locator(".panel-foot").get_by_role("button", name="닫기").click()
    expect(panel).to_be_hidden()
    expect(page).to_have_url(quote_url)


def test_reload_keeps_panel(logged_in: Page, base_url: str) -> None:
    """오른쪽 패널을 연 채 새로고침하면 목록 위 패널 그대로 (12/22).
    닫으면 목록, 뒤로 가도 다시 열리지 않는다."""
    page = logged_in
    page.goto(base_url + "/sales/quotes")
    panel = open_detail(page, page.get_by_role("link", name=re.compile(r"^QT-\d{8}-\d{3}$")))
    title = panel.locator(".panel-title").inner_text()
    quote_url = page.url
    page.reload()
    expect(panel.locator(".panel-title")).to_have_text(title)
    expect(page).to_have_url(quote_url)
    expect(
        page.locator("main table a[href^='/sales/quotes/']").first
    ).to_be_visible()  # 아래는 목록

    # 패널 안 다른 상세(품목)로 옮긴 뒤 새로고침해도 그 패널, '이전 화면' 기록은 없어진다
    panel.locator("a[href*='step=2']").first.click()
    link = panel.locator("#quote-body table a[href^='/masterdata/items/']").first
    item_url = base_url + (link.get_attribute("href") or "")
    link.click()
    expect(page).to_have_url(item_url)
    page.reload()
    expect(panel.locator("nav.tabs")).to_be_visible()
    expect(page).to_have_url(item_url)
    panel.locator(".panel-foot").get_by_role("button", name="닫기").click()
    expect(panel).to_be_hidden()
    expect(page).to_have_url(base_url + "/sales/quotes")
    expect(page.locator("main table a[href^='/sales/quotes/']").first).to_be_visible()
    page.go_back()
    page.wait_for_timeout(300)
    expect(panel).to_be_hidden()

    # 전체 화면 견적에서 연 품목 패널도: 새로고침하면 견적 위 패널
    page.goto(quote_url + "?step=2")
    page.locator("#quote-body table a[href^='/masterdata/items/']").first.click()
    expect(page).to_have_url(item_url)
    page.reload()
    expect(panel.locator("nav.tabs")).to_be_visible()
    expect(page.locator("main #quote-body")).to_be_visible()
    panel.locator(".panel-foot").get_by_role("button", name="닫기").click()
    expect(page).to_have_url(quote_url + "?step=2")
