"""E2E: 기준정보 화면 (데모 데이터 필요: uv run goodpackerp seed-demo)."""

import re

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.nav import open_detail, open_menu

pytestmark = pytest.mark.e2e


def test_item_tabs_and_save_toast(logged_in: Page) -> None:
    page = logged_in
    open_menu(page, "기준정보", "품목 대장", "완제품")
    page.get_by_placeholder("코드·품목명·고객").fill("칼라합지박스")
    expect(page).to_have_url(re.compile(r"[?&]q="))  # 검색 결과가 온 뒤에 누른다
    panel = open_detail(page, page.get_by_role("link", name="F001050002300"))
    expect(panel.locator(".panel-title")).to_have_text("칼라합지박스 (패드 2장 세트)")

    tabs = panel.locator("nav.tabs")
    tabs.get_by_role("link", name="구성품", exact=True).click()
    expect(panel.locator("#tab")).to_contain_text("I001050005100")
    expect(page).to_have_url(re.compile(r"tab=components"))
    tabs.get_by_role("link", name="공정", exact=True).click()
    expect(panel.locator("#tab")).to_contain_text("무광 / 실크 → 은박")

    tabs.get_by_role("link", name="기본 정보", exact=True).click()
    panel.locator(".panel-foot").get_by_role("button", name="저장").click()
    expect(page.locator(".toast")).to_have_text("저장했어요")
    expect(page).not_to_have_url(re.compile(r"msg="))


def test_layout_shows_utilization(logged_in: Page) -> None:
    page = logged_in
    open_menu(page, "기준정보", "판 대장", "판")  # 판 대장은 기준정보 (12/24)
    panel = open_detail(page, page.get_by_role("link", name="L00105001201"))

    def stat(label: str) -> float:
        box = panel.locator(".stats > div", has=page.get_by_text(label, exact=True))
        m = re.match(r"[\d.]+", box.locator(".stat").inner_text())
        assert m, label
        return float(m[0])

    # 값은 데모 판 구성의 원지 규격에 따라 다르므로 화면의 면적으로 확인한다 (93.1은 서비스 테스트)
    expected = stat("칼사이즈 면적") / stat("시트 면적") * 100  # 칼사이즈는 판에 하나
    assert abs(stat("칼사이즈 사용률") - expected) < 0.5
    # 박스 면적·박스 사용률도 함께 (12/28)
    assert abs(stat("박스 사용률") - stat("박스 면적") / stat("시트 면적") * 100) < 0.5
    # 판 화면은 탭 (12/24): 앉은 제품 · 판 공정
    tabs = panel.locator("nav.tabs")
    tabs.get_by_role("link", name="앉은 제품", exact=True).click()
    expect(panel.locator("#tab table").first).to_contain_text("100.0%")  # 조 수 배부
    tabs.get_by_role("link", name="판 공정", exact=True).click()
    expect(panel.locator("#tab")).to_contain_text("판 공정 (분할 전)")


def test_master_list_and_import_page(logged_in: Page) -> None:
    page = logged_in
    open_menu(page, "기준정보", "거래처 대장", "고객")
    expect(page.get_by_role("link", name="00105")).to_be_visible()
    page.locator(".page-actions").get_by_role("link", name="엑셀 일괄 등록").click()
    expect(page.get_by_role("heading", name="1. 양식 내려받기")).to_be_visible()
