"""E2E: 작업계획·소부 작업 목록 (데모 데이터 필요: uv run goodpackerp seed-demo).

데이터는 바꾸지 않는다 (근무조 저장·확정은 서비스 테스트에서 확인).
"""

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e


def test_work_plan_and_plates(logged_in: Page) -> None:
    page = logged_in
    page.get_by_role("button", name="생산관리").click()
    page.get_by_role("link", name="작업계획", exact=True).click()
    expect(page.locator("#plan-list select[name='slot']").first).to_be_visible()
    expect(page.locator("main")).to_contain_text("내일 주간")
    page.get_by_role("link", name="작업지시", exact=True).click()
    expect(page.locator("main")).to_contain_text("착수 조건")
    plates = page.locator("nav a[href='/production/plates']")  # 소부 작업 = 디자인 › 출력 (12/16)
    if not plates.is_visible():
        page.get_by_role("button", name="디자인").click()
    plates.click()
    expect(page.locator("main")).to_contain_text("필요 시각")
