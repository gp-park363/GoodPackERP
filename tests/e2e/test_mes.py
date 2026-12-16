"""E2E: MES 메뉴·외주 발주 화면 (데모 데이터 필요: uv run goodpackerp seed-demo).

데이터는 바꾸지 않는다 (실적·출고는 서비스 테스트에서 확인).
"""

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e


def test_mes_menu_and_outsource(logged_in: Page) -> None:
    page = logged_in
    page.get_by_role("button", name="생산현장").click()
    page.get_by_role("link", name="실적 입력", exact=True).click()
    expect(page.get_by_label("작업지시 번호")).to_be_visible()
    page.locator("nav a[href='/mes/wip']").click()
    expect(page.locator("main")).to_be_visible()
    outsource = page.locator("nav a[href='/outsource/orders']")
    if not outsource.is_visible():
        page.get_by_role("button", name="생산관리").click()
    outsource.click()
    expect(page.locator("main")).to_contain_text("OS-")
    page.locator("main a[href^='/outsource/orders/']").first.click()
    expect(page.locator("main")).to_contain_text("재공 흐름")
