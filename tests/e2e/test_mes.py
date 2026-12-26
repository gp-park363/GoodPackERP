"""E2E: MES 메뉴·외주 발주 화면 (데모 데이터 필요: uv run goodpackerp seed-demo).

데이터는 바꾸지 않는다 (실적·출고는 서비스 테스트에서 확인).
"""

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.nav import open_detail, open_menu

pytestmark = pytest.mark.e2e


def test_mes_menu_and_outsource(logged_in: Page) -> None:
    page = logged_in
    open_menu(page, "생산현장", "실적 입력")
    expect(page.get_by_label("작업지시 번호")).to_be_visible()
    open_menu(page, "생산현장", "재공 현황")
    open_menu(page, "생산관리", "외주")  # 외주 발주는 영업, 생산관리는 「외주」 (12/24)
    expect(page.locator("main")).to_contain_text("OS-")
    panel = open_detail(page, page.locator("main a[href^='/outsource/orders/']"))
    expect(panel).to_contain_text("재공 흐름")
