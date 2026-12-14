"""E2E: 기준정보 화면 (데모 데이터 필요: uv run goodpackerp seed-demo)."""

import re

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e


def test_item_tabs_and_save_toast(logged_in: Page) -> None:
    page = logged_in
    page.get_by_role("link", name="품목", exact=True).click()
    page.get_by_placeholder("코드·품목명·고객").fill("칼라합지박스")
    page.get_by_role("link", name="F001050002300").click()
    expect(page.get_by_role("heading", level=1)).to_have_text("칼라합지박스 (속지 2장 세트)")

    page.get_by_role("link", name="구성품", exact=True).click()
    expect(page.locator("#tab")).to_contain_text("I001050005100")
    expect(page).to_have_url(re.compile(r"tab=components"))
    page.get_by_role("link", name="라우팅", exact=True).click()
    expect(page.locator("#tab")).to_contain_text("무광 / 실크 → 은박")

    page.get_by_role("link", name="기본 정보", exact=True).click()
    page.get_by_role("button", name="저장").click()
    expect(page.locator(".toast")).to_have_text("저장했어요")
    expect(page).not_to_have_url(re.compile(r"msg="))


def test_layout_shows_utilization(logged_in: Page) -> None:
    page = logged_in
    page.get_by_role("link", name="합판 구성", exact=True).click()
    page.get_by_role("link", name="L00105001201").click()
    expect(page.locator(".stat").nth(2)).to_contain_text("90.9")
    expect(page.locator("#layout-body table")).to_contain_text("100.0%")  # 조 수 배부, 속지 0


def test_master_list_and_import_page(logged_in: Page) -> None:
    page = logged_in
    page.get_by_role("link", name="고객", exact=True).click()
    expect(page.get_by_role("link", name="00105")).to_be_visible()
    page.locator(".page-actions").get_by_role("link", name="엑셀 일괄 등록").click()
    expect(page.get_by_role("heading", name="1. 양식 내려받기")).to_be_visible()
