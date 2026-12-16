"""E2E: 출하·재무 메뉴 (데모 데이터 필요: uv run goodpackerp seed-demo).

데이터는 바꾸지 않는다 (출하 확정·마감은 서비스 테스트에서 확인).
"""

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e


def test_shipping_and_costing_menu(logged_in: Page) -> None:
    page = logged_in
    link = page.locator("nav a[href='/shipping/shipments']")
    if not link.is_visible():  # 메뉴 그룹 열림 상태는 이전 화면에서 이어진다
        page.get_by_role("button", name="출하").click()
    link.click()
    page.locator("main a[href='/shipping/shipments?view=all']").click()
    expect(page.locator("main")).to_contain_text("SH-")
    costing = page.locator("nav a[href='/costing/jobs']")
    if not costing.is_visible():
        page.get_by_role("button", name="재무").click()
    page.locator("nav a[href='/costing/jobs']").click()
    page.locator("main a[href^='/costing/jobs/']").first.click()
    expect(page.locator("main")).to_contain_text("공동원가")
    page.locator("nav a[href='/costing/close']").click()
    expect(page.locator("main")).to_contain_text("매출 확정")
    page.locator("nav a[href='/costing/pnl']").click()
    expect(page.locator("main")).to_contain_text("매출 총이익")
