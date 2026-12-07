"""E2E: Job·발주·입고 화면 (데모 데이터 필요: uv run goodpackerp seed-demo).

데이터는 바꾸지 않는다.
"""

import re

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e


def test_job_detail_shows_mrp_and_prep(logged_in: Page) -> None:
    page = logged_in
    page.get_by_role("button", name="Job·구매·발주").click()  # 메뉴 묶음 펼치기
    page.get_by_role("link", name="Job", exact=True).click()
    page.get_by_role("link", name=re.compile(r"^SO-\d{8}-\d{3}-J\d{2}$")).first.click()
    expect(page.get_by_text("자재 소요 (MRP)")).to_be_visible()
    expect(page.get_by_text("준비 작업", exact=True)).to_be_visible()
    expect(page.locator("main")).to_contain_text("편성 가능일")


def test_purchase_order_detail(logged_in: Page) -> None:
    page = logged_in
    page.get_by_role("button", name="Job·구매·발주").click()
    page.get_by_role("link", name="발주", exact=True).click()
    page.get_by_text("전체", exact=True).click()
    page.get_by_role("link", name=re.compile(r"^PO-\d{8}-\d{3}$")).first.click()
    expect(page.locator("main")).to_contain_text("발주 수량")
    page.get_by_role("link", name="입고", exact=True).click()  # 현재 메뉴 묶음은 열려 있다
    expect(page.locator("main")).to_contain_text("입고")
