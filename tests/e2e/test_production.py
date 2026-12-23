"""E2E: Job·발주·입고 화면 (데모 데이터 필요: uv run goodpackerp seed-demo).

데이터는 바꾸지 않는다.
"""

import re

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.nav import open_detail, open_menu

pytestmark = pytest.mark.e2e


def test_job_detail_shows_mrp_and_prep(logged_in: Page) -> None:
    page = logged_in
    open_menu(page, "생산관리", "Job")
    panel = open_detail(page, page.get_by_role("link", name=re.compile(r"^SO-\d{8}-\d{3}-J\d{2}$")))
    expect(panel.get_by_text("자재 소요 (MRP)")).to_be_visible()
    expect(panel.get_by_text("준비 작업", exact=True)).to_be_visible()
    expect(panel).to_contain_text("편성 가능일")


def test_purchase_order_detail(logged_in: Page) -> None:
    page = logged_in
    open_menu(page, "생산관리", "원지·원단", "발주")
    page.locator(".tab-stats").get_by_role("link", name=re.compile("^전체")).click()
    panel = open_detail(page, page.get_by_role("link", name=re.compile(r"^PO-\d{8}-\d{3}$")))
    expect(panel).to_contain_text("발주 수량")
    panel.locator(".panel-foot").get_by_role("button", name="닫기").click()
    expect(panel).to_be_hidden()
    open_menu(page, "생산관리", "원지·원단", "입고")
    expect(page.locator("main")).to_contain_text("입고")
