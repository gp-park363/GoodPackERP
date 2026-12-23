"""E2E: 출하·경리 메뉴 (데모 데이터 필요: uv run goodpackerp seed-demo).

데이터는 바꾸지 않는다 (출하 확정·마감은 서비스 테스트에서 확인).
"""

import re

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.nav import open_detail, open_menu

pytestmark = pytest.mark.e2e


def test_shipping_and_costing_menu(logged_in: Page) -> None:
    page = logged_in
    open_menu(page, "출하", "출하 관리", "출하")
    page.locator(".tab-stats").get_by_role("link", name=re.compile("^전체")).click()
    expect(page.locator("main")).to_contain_text("SH-")
    open_menu(page, "경리", "Job 원가")
    panel = open_detail(page, page.locator("main a[href^='/costing/jobs/']"))
    expect(panel).to_contain_text("공동원가")
    panel.locator(".panel-foot").get_by_role("button", name="닫기").click()
    expect(panel).to_be_hidden()
    open_menu(page, "경리", "월 마감")
    expect(page.locator("main")).to_contain_text("매출 확정")
    open_menu(page, "경리", "손익 리포트")
    expect(page.locator("main")).to_contain_text("매출 총이익")
