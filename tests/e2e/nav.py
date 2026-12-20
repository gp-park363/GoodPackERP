"""E2E 공통 동작: 왼쪽 대메뉴 → 탭 → 하위 메뉴, 목록에서 오른쪽 패널 열기 (화면 구성 v2)."""

import re

from playwright.sync_api import Locator, Page, expect


def open_menu(page: Page, menu: str, tab: str | None = None, sub: str | None = None) -> None:
    """대메뉴(왼쪽) → 탭 → 하위 메뉴 순으로 누르고, 그때마다 화면이 바뀐 것을 확인한다.

    이미 열려 있는 메뉴는 다시 누르지 않는다 (화면이 바뀌는 중에 다음 메뉴를 누르지 않게)."""
    link = page.locator(f".v2-nav a[data-menu='{menu}']")
    if link.get_attribute("aria-current") is None:
        link.click()
        expect(link).to_have_attribute("aria-current", "true")
    for row, label in ((".v2-tabs", tab), (".v2-subtabs", sub)):
        if label is None:
            continue
        link = page.locator(row).get_by_role("link", name=label, exact=True)
        if link.get_attribute("aria-current") is None:
            link.click()
            expect(link).to_have_attribute("aria-current", re.compile("true|page"))
    settled(page)


def settled(page: Page) -> None:
    """htmx가 화면 교체를 끝낼 때까지 기다린다 (그 전에 입력하면 검색칸이 아직 반응하지 않는다)."""
    busy = page.locator(".htmx-request, .htmx-swapping, .htmx-settling, .htmx-added")
    expect(busy).to_have_count(0)


def open_detail(page: Page, link: Locator) -> Locator:
    """목록의 링크를 눌러 오른쪽 패널로 상세를 연다."""
    link.first.click()
    panel = page.locator("#gp-panel")
    expect(panel.locator(".panel-title")).to_be_visible()
    return panel
