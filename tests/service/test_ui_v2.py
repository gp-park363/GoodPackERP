"""화면 구성 전환 (classic ↔ v2): 기본은 기존 화면 그대로, 설정·미리보기로 v2, 되돌리면 classic.

v2: 왼쪽 대메뉴 → 제목 → 하위 탭, 신규는 팝업 틀, 상세는 오른쪽 패널 틀 (같은 주소·같은 템플릿).
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import setting
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Quote, SalesOrder
from app.web.erp import ui
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db

PANEL = {"HX-Request": "true", "X-GP-Frame": "panel"}
MODAL = {"HX-Request": "true", "X-GP-Frame": "modal"}


@pytest.fixture
def v2(client: TestClient, db: Session) -> TestClient:  # noqa: F811
    assert seed_sales_demo(db)
    client.cookies.set(ui.PREVIEW_COOKIE, "v2")
    return client


def test_classic_is_default_and_unchanged(client: TestClient) -> None:  # noqa: F811
    page = ok(client, "/sales/orders")
    assert 'class="erp-nav"' in page and "v2-shell" not in page and "v2.css" not in page
    assert "새 화면 미리보기" in page  # 사용자 메뉴에서 미리 볼 수 있다
    # 틀 헤더는 classic에서 무시한다 (기존 부분 요청 동작 그대로)
    assert "<html" in client.get("/sales/orders", headers={"X-GP-Frame": "panel"}).text


def test_v2_shell_menu_title_tabs(v2: TestClient) -> None:
    page = ok(v2, "/sales/orders")
    assert "v2-shell theme-v2" in page and "v2.css" in page and "ui-v2.js" in page
    assert '<h1 class="page-title">견적·디자인·수주</h1>' in page  # 제목 = 대메뉴
    for href in ("/sales/quotes", "/sales/requests", "/sales/designs"):
        assert f'class="tab" href="{href}"' in page  # 하위 메뉴 = 탭
    assert 'class="tab is-active" href="/sales/orders"' in page
    assert 'data-tab="/sales/orders"' in page  # 이 탭 아래 상세는 패널로
    assert "기존 화면으로 보기" in page
    # 대메뉴 나누기: 출하·원가 → 출하 / 원가, 기준정보의 전체·엑셀은 버튼
    assert ">출하</span>" in page and ">원가</span>" in page and ">출하·원가<" not in page
    md = ok(v2, "/masterdata/customers")
    assert 'class="btn btn-secondary" href="/masterdata">기준정보 전체' in md
    assert 'class="tab" href="/masterdata/import"' not in md
    # 화면에 같은 이름 버튼(이 기준정보의 엑셀 등록)이 있으면 메뉴 버튼은 뺀다
    assert md.count(">엑셀 일괄 등록<") == 1
    assert 'href="/masterdata/import">엑셀 일괄 등록' in ok(v2, "/masterdata/items")


def test_v2_every_menu_opens(v2: TestClient) -> None:
    """v2의 모든 대메뉴·탭·버튼 메뉴가 열린다 (시스템 관리자)."""
    hrefs = {i.href for s in ui.nav.NAV for g in s.groups for i in g.items}
    hrefs |= {g.href for s in ui.nav.NAV for g in s.groups if g.href}
    for href in sorted(hrefs):
        page = ok(v2, href)
        assert "v2-shell" in page, href


def test_detail_in_panel_frame(v2: TestClient, db: Session) -> None:
    o = db.scalar(select(SalesOrder))
    q = db.scalar(select(Quote))
    assert o and q
    full = ok(v2, f"/sales/orders/{o.id}")  # 주소로 바로 열면 전체 화면 (탭은 유지)
    assert "v2-shell" in full and 'class="tab is-active" href="/sales/orders"' in full
    assert f'<h1 class="page-title">{o.code}' in full or o.code in full
    panel = v2.get(f"/sales/orders/{o.id}", headers=PANEL)
    assert panel.status_code == 200
    body = panel.text
    assert "<html" not in body and "v2-shell" not in body
    assert 'class="panel-head"' in body and 'class="panel-foot"' in body and o.code in body
    assert "data-ui-full" in body and "data-ui-close" in body
    # 패널 안의 탭 부분 요청은 기존대로 블록만
    part = v2.get(
        f"/sales/orders/{o.id}?tab=check", headers={"HX-Request": "true", "HX-Target": "tab"}
    )
    assert "<html" not in part.text and "panel-head" not in part.text
    assert 'class="panel-head"' in v2.get(f"/sales/quotes/{q.id}", headers=PANEL).text


def test_new_in_modal_frame(v2: TestClient) -> None:
    for href in (
        "/sales/orders/new",
        "/sales/quotes/new",
        "/masterdata/customers/new",
        "/admin/users/new",
    ):
        r = v2.get(href, headers=MODAL)
        assert r.status_code == 200, href
        assert 'class="modal-box"' in r.text and "<html" not in r.text, href
        assert "<form" in r.text, href
    # 필드 오류(422)는 팝업 틀로 다시 그린다
    r = v2.post(
        "/masterdata/customers/new", data={"name": ""}, headers={**MODAL, "HX-Boosted": "true"}
    )
    assert r.status_code == 422 and 'class="modal-box"' in r.text and "field-error" in r.text


def test_preview_cookie_switch(client: TestClient) -> None:  # noqa: F811
    r = client.post(
        "/ui/preview",
        data={"shell": "v2"},
        headers={"HX-Request": "true", "Referer": "http://testserver/sales/orders?q=1"},
    )
    assert r.status_code == 204 and r.headers["HX-Redirect"] == "/sales/orders?q=1"
    assert client.cookies.get(ui.PREVIEW_COOKIE) == "v2"
    assert "v2-shell" in ok(client, "/sales/orders")
    # 기존 화면으로: 회사 기본값(classic)과 같으므로 쿠키를 지운다
    client.post("/ui/preview", data={"shell": "classic"}, headers={"HX-Request": "true"})
    assert client.cookies.get(ui.PREVIEW_COOKIE) is None
    assert "v2-shell" not in ok(client, "/sales/orders")
    # 돌아갈 곳을 모르면 홈으로 (외부 Referer는 출처 검사가 먼저 막는다)
    r = client.post("/ui/preview", data={"shell": "v2"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"


def test_company_setting_and_rollback(client: TestClient, db: Session) -> None:  # noqa: F811
    assert "화면 구성" in ok(client, "/admin/settings")
    r = client.post(
        "/admin/settings/ui-shell", data={"shell": "v2"}, headers={"HX-Request": "true"}
    )
    assert r.status_code == 204
    assert setting.get(db, ui.UI_SHELL) == "v2"
    client.post(
        "/admin/settings/ui-shell", data={"shell": "classic"}, headers={"HX-Request": "true"}
    )
    assert setting.get(db, ui.UI_SHELL) == "classic"  # 되돌리기: 기본값으로 (DB 값 삭제)
    assert db.get(setting.SettingRow, "ui.shell") is None
    r = client.post("/admin/settings/ui-shell", data={"shell": "x"}, headers={"HX-Request": "true"})
    assert r.status_code >= 400


def test_full_detail_return_and_dark_mode(v2: TestClient, db: Session) -> None:
    o = db.scalar(select(SalesOrder))
    assert o
    full = ok(v2, f"/sales/orders/{o.id}?tab=lines")
    # 전체 화면 상세: 목록으로 · 패널로 보기 (같은 상세를 목록 위 패널로)
    assert 'href="/sales/orders" data-ui-back' in full
    assert f'href="/sales/orders?panel=/sales/orders/{o.id}%3Ftab%3Dlines" data-ui-to-panel' in full
    assert "data-ui-back" not in ok(v2, "/sales/orders")  # 목록에는 없다
    assert "data-ui-to-panel" not in ok(v2, "/sales/orders/new")
    # 다크 모드: 쿠키로 서버가 처음부터 그린다 (화면 이동 때 깜박임 없음)
    assert "theme-dark" not in ok(v2, "/sales/orders") and "data-ui-theme" in full
    v2.cookies.set("gp-theme", "dark")
    assert "v2-shell theme-v2 theme-dark" in ok(v2, "/sales/orders")


def test_menu_and_tab_stats(v2: TestClient, db: Session) -> None:
    from sqlalchemy import func

    from app.domain.sales import rules as sales_rules
    from app.domain.sales.models import Design

    page = ok(v2, "/sales/orders")
    # 지표는 화면을 그린 뒤 따로 불러온다
    assert 'hx-get="/ui/stats/menu?m=%EA%B2%AC' in page and 'class="menu-stats"' in page
    assert 'hx-get="/ui/stats/tab?t=/sales/orders"' in page
    assert "has-tab-stats" in page
    assert (
        'chip chip-grey">' not in page.split('page-title-row"')[1].split("</header>")[0]
    )  # N건 빼기
    menu = ok(v2, "/ui/stats/menu?m=견적·디자인·수주")
    for label in ("견적 제출 대기", "의뢰 접수 대기", "컨펌 대기", "납기 위험"):
        assert label in menu
    open_designs = db.scalar(
        select(func.count()).select_from(Design).where(Design.status.in_(sales_rules.DESIGN_OPEN))
    )
    assert f"컨펌 대기</span> <b>{open_designs}</b>" in menu
    # 1건이면 목록?panel=상세 로 바로 연다
    draft = db.scalars(select(Quote).where(Quote.status == "draft")).all()
    if len(draft) == 1:
        assert f"/sales/quotes?status=draft&amp;panel=%2Fsales%2Fquotes%2F{draft[0].id}" in menu
    # 탭 지표: 상태 분포 + 주의, 지금 고른 지표 표시
    tab = ok(v2, "/ui/stats/tab?t=/sales/orders")
    assert 'class="tab-stat is-active" href="/sales/orders"' in tab and "납기 위험" in tab
    tab = ok(v2, "/ui/stats/tab?t=/sales/orders&flag=risk")
    assert 'is-active" href="/sales/orders?flag=risk"' in tab
    designs = ok(v2, "/ui/stats/tab?t=/sales/designs&view=all&status=sent")
    assert 'is-active" href="/sales/designs?view=all&amp;status=sent"' in designs
    # 디자인 목록 상태 필터 (탭 지표에서 누를 때)
    assert ok(v2, "/sales/designs?view=all&status=sent")
    # 지표가 없는 대메뉴·탭, 모르는 값
    assert "stat-pill" not in ok(v2, "/ui/stats/menu?m=관리")
    assert "tab-stat" not in ok(v2, "/ui/stats/tab?t=/nope")
    assert "menu-stats" not in ok(v2, "/admin/users")


def test_stats_respect_permission(client: TestClient, make_user) -> None:  # noqa: F811
    from tests.service.test_auth import login

    c = TestClient(client.app)
    login(c, make_user(roles=()))  # 권한 없는 사용자
    assert "stat-pill" not in c.get("/ui/stats/menu?m=견적·디자인·수주").text
    assert "tab-stat" not in c.get("/ui/stats/tab?t=/sales/orders").text
