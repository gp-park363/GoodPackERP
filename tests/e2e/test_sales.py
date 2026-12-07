"""E2E: 견적·디자인·수주 화면 (데모 데이터 필요: uv run goodpackerp seed-demo).

데이터는 바꾸지 않는다.
"""

import re

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e


def test_order_tabs_show_check_and_jobs(logged_in: Page) -> None:
    page = logged_in
    page.get_by_role("button", name="견적·디자인·수주").click()  # 메뉴 묶음 펼치기
    page.get_by_role("link", name="수주", exact=True).click()
    page.get_by_role("link", name=re.compile(r"^SO-\d{8}-\d{3}$")).first.click()
    page.get_by_role("link", name=re.compile("^확정 검증")).click()
    expect(page.locator("#tab")).to_contain_text("수주 확정 검증")
    expect(page).to_have_url(re.compile(r"tab=check"))
    page.get_by_role("link", name="합판", exact=True).click()
    expect(page.locator("#tab")).to_contain_text("투입 시트")


def test_quote_shows_tiers(logged_in: Page) -> None:
    page = logged_in
    page.get_by_role("button", name="견적·디자인·수주").click()
    page.get_by_role("link", name="견적", exact=True).click()
    page.get_by_role("link", name=re.compile(r"^QT-\d{8}-\d{3}$")).first.click()
    expect(page.locator("#quote-body table").first).to_contain_text("견적 단가")  # 최신 견적
    page.get_by_text("공정비 산출 근거").first.click()
    expect(page.get_by_text("과금 수량").first).to_be_visible()
