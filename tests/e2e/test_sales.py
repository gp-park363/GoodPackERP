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
