"""E2E (Playwright). 앱을 띄운 뒤 실행: make e2e"""

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.nav import open_menu

pytestmark = pytest.mark.e2e


def test_login_required(page: Page, base_url: str) -> None:
    page.goto(base_url + "/admin/settings")
    expect(page.get_by_role("button", name="로그인")).to_be_visible()


def test_toast_appears(logged_in: Page, base_url: str) -> None:
    logged_in.goto(base_url + "/demo")
    logged_in.get_by_role("button", name="저장하기").click()
    expect(logged_in.locator(".toast")).to_have_text("저장했어요")


def test_error_toast_appears(logged_in: Page, base_url: str) -> None:
    logged_in.goto(base_url + "/demo")
    logged_in.get_by_role("button", name="확정하기(오류 예시)").click()
    expect(logged_in.locator(".toast-error")).to_contain_text("디자인 컨펌")


def test_settings_page_and_logout(logged_in: Page, base_url: str) -> None:
    open_menu(logged_in, "시스템 관리", "운영 설정")
    expect(logged_in.get_by_role("heading", name="번호 형식")).to_be_visible()
    logged_in.locator(".user-chip").click()
    logged_in.get_by_role("button", name="로그아웃").click()
    expect(logged_in.get_by_role("button", name="로그인")).to_be_visible()
