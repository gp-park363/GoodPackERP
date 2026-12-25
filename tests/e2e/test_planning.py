"""E2E: 작업계획·소부 작업 목록 (데모 데이터 필요: uv run goodpackerp seed-demo).

데이터는 바꾸지 않는다 (근무조 저장·확정은 서비스 테스트에서 확인).
"""

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.nav import open_menu

pytestmark = pytest.mark.e2e


def test_work_plan_and_plates(logged_in: Page) -> None:
    page = logged_in
    open_menu(page, "생산관리", "작업", "계획")
    expect(page.locator("#plan-list select[name='slot']").first).to_be_visible()
    expect(page.locator("main")).to_contain_text("내일 주간")
    open_menu(page, "생산관리", "작업", "지시")
    expect(page.locator("main")).to_contain_text("착수 조건")
    open_menu(page, "디자인", "출력", "출력 작업")  # 소부는 출력실 (12/16), 12/25 출력 작업
    expect(page.locator("main")).to_contain_text("필요 시각")
