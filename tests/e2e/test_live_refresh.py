"""생산 화면 자동 갱신 (12/22): data-live 영역은 같은 주소를 다시 읽어 그 영역과 상태 칸만 바꾼다.

데이터 없이 시험하려고 다시 읽는 응답(X-GP-Live)을 가로채 글자를 바꿔 돌려준다.
"""

import pytest
from playwright.sync_api import Page, Route, expect

pytestmark = pytest.mark.e2e
URL = "/production/work-orders"


def _fake(route: Route) -> None:
    if route.request.headers.get("x-gp-live") != "1":
        route.continue_()
        return
    res = route.fetch()
    body = res.text().replace("건</span>", "건 · 갱신</span>", 1)
    body = body.replace('<section class="card">', '<section class="card"><p>새로 읽은 화면</p>', 1)
    route.fulfill(response=res, body=body)


def test_live_area_refreshes(logged_in: Page, base_url: str) -> None:
    page = logged_in
    page.goto(base_url + URL)
    expect(page.locator("[data-live]")).to_have_count(1)
    page.route("**" + URL + "*", _fake)
    with page.expect_response(lambda r: r.request.headers.get("x-gp-live") == "1"):
        page.evaluate("window.gpLiveRefresh()")
    expect(page.locator("[data-live]")).to_contain_text("새로 읽은 화면")
    expect(page.locator("[data-page-status]")).to_contain_text("갱신")
    expect(page.locator("[data-live]")).to_have_count(1)


def test_live_waits_while_typing(logged_in: Page, base_url: str) -> None:
    page = logged_in
    page.goto(base_url + URL)
    page.route("**" + URL + "*", _fake)
    # 작업지시 화면은 공정 칩으로 거른다 (12/23): 입력 칸을 하나 넣어 입력 중을 만든다
    page.locator("[data-live] section.card").first.evaluate(
        "el => el.insertAdjacentHTML('afterbegin', '<input id=e2e-typing>')"
    )
    page.locator("#e2e-typing").focus()  # 입력 중
    page.evaluate("window.gpLiveRefresh()")
    page.wait_for_timeout(500)
    expect(page.locator("[data-live]")).not_to_contain_text("새로 읽은 화면")
