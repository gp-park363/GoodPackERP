"""화면 구성 (v2 확정, 기본값): 설정·개인 메뉴로 classic(기존 화면)으로 되돌릴 수 있다.

v2: 왼쪽 대메뉴 → 제목 → 하위 탭, 신규는 팝업 틀, 상세는 오른쪽 패널 틀 (같은 주소·같은 템플릿).
"""

from urllib.parse import quote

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
    return client  # 기본값이 v2


@pytest.fixture
def classic(client: TestClient) -> TestClient:  # noqa: F811
    client.cookies.set(ui.PREVIEW_COOKIE, "classic")
    return client


def test_v2_is_default(client: TestClient) -> None:  # noqa: F811
    assert ui.UI_SHELL.default == "v2"
    page = ok(client, "/sales/orders")
    assert "v2-shell" in page and "기존 화면으로 보기" in page


def test_classic_still_available_and_unchanged(classic: TestClient) -> None:
    page = ok(classic, "/sales/orders")
    assert 'class="erp-nav"' in page and "v2-shell" not in page and "v2.css" not in page
    assert "새 화면으로 보기" in page  # 사용자 메뉴에서 돌아갈 수 있다
    # 틀 헤더는 classic에서 무시한다 (기존 부분 요청 동작 그대로)
    assert "<html" in classic.get("/sales/orders", headers={"X-GP-Frame": "panel"}).text


def test_v2_shell_menu_title_tabs(v2: TestClient) -> None:
    page = ok(v2, "/sales/orders")
    assert "v2-shell theme-v2" in page and "v2.css" in page and "ui-v2.js" in page
    assert '<h1 class="page-title">영업</h1>' in page  # 제목 = 대메뉴
    assert 'class="tab" href="/sales/quotes"' in page  # 묶음 = 탭 (12/17 영업 묶음)
    assert 'class="" href="/sales/release"' in page  # 묶음 안 하위 메뉴
    assert 'class="tab is-active" href="/sales/orders"' in page
    assert 'data-tab="/sales/orders"' in page  # 이 탭 아래 상세는 패널로
    assert "기존 화면으로 보기" in page
    # 부서별 대메뉴 (12/16), 기준정보의 전체·엑셀은 버튼
    for label in ("기준정보", "영업", "디자인", "생산관리", "생산현장", "출하", "자재구매", "재무"):
        assert f">{label}</span>" in page, label
    assert ">출하·원가<" not in page and ">원가</span>" not in page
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
    # 회사 기본값(v2)과 같으므로 쿠키를 지운다
    assert client.cookies.get(ui.PREVIEW_COOKIE) is None
    assert "v2-shell" in ok(client, "/sales/orders")
    # 기존 화면으로: 개인 쿠키
    client.post("/ui/preview", data={"shell": "classic"}, headers={"HX-Request": "true"})
    assert client.cookies.get(ui.PREVIEW_COOKIE) == "classic"
    assert "v2-shell" not in ok(client, "/sales/orders")
    # 돌아갈 곳을 모르면 홈으로 (외부 Referer는 출처 검사가 먼저 막는다)
    r = client.post("/ui/preview", data={"shell": "v2"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"


def test_company_setting_and_rollback(client: TestClient, db: Session) -> None:  # noqa: F811
    assert "화면 구성" in ok(client, "/admin/settings")
    r = client.post(
        "/admin/settings/ui-shell", data={"shell": "classic"}, headers={"HX-Request": "true"}
    )
    assert r.status_code == 204
    assert setting.get(db, ui.UI_SHELL) == "classic"  # 되돌리기
    client.post("/admin/settings/ui-shell", data={"shell": "v2"}, headers={"HX-Request": "true"})
    assert setting.get(db, ui.UI_SHELL) == "v2"  # 기본값으로 (DB 값 삭제)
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
    assert 'hx-get="/ui/stats/menu?m=%EC%98%81%EC%97%85"' in page and 'class="menu-stats"' in page
    assert 'hx-get="/ui/stats/tab?t=/sales/orders"' in page
    assert "has-tab-stats" in page
    assert (
        'chip chip-grey">' not in page.split('page-title-row"')[1].split("</header>")[0]
    )  # N건 빼기
    menu = ok(v2, "/ui/stats/menu?m=영업")
    for label in ("견적 제출 대기", "납기 위험"):
        assert label in menu
    menu = ok(v2, "/ui/stats/menu?m=디자인")
    for label in ("의뢰 접수 대기", "컨펌 대기"):
        assert label in menu
    open_designs = db.scalar(
        select(func.count()).select_from(Design).where(Design.status.in_(sales_rules.DESIGN_OPEN))
    )
    assert f"컨펌 대기</span> <b>{open_designs}</b>" in menu
    # 1건이면 목록?panel=상세 로 바로 연다
    draft = db.scalars(select(Quote).where(Quote.status == "draft")).all()
    if len(draft) == 1:
        sales = ok(v2, "/ui/stats/menu?m=영업")
        assert f"/sales/quotes?status=draft&amp;panel=%2Fsales%2Fquotes%2F{draft[0].id}" in sales
    # 탭 지표: 상태 분포 + 주의, 지금 고른 지표 표시
    tab = ok(v2, "/ui/stats/tab?t=/sales/orders")
    assert 'class="tab-stat is-active" href="/sales/orders"' in tab and "납기 위험" in tab
    tab = ok(v2, "/ui/stats/tab?t=/sales/orders&flag=risk")
    assert 'is-active" href="/sales/orders?flag=risk"' in tab
    designs = ok(v2, "/ui/stats/tab?t=/sales/designs&view=all&status=sent&who=all")
    assert 'is-active" href="/sales/designs?view=all&amp;status=sent&amp;who=all"' in designs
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
    assert "stat-pill" not in c.get("/ui/stats/menu?m=영업").text
    assert "tab-stat" not in c.get("/ui/stats/tab?t=/sales/orders").text


MENU_LABELS = {
    "기준정보": ("미완 품목", "품목 확인 대기"),
    "디자인": ("의뢰 접수 대기", "합판 작성 중", "목형 발주 대기", "목형 입고 대기", "오늘 소부"),
    "생산관리": ("납기 위험 Job", "계획 대기", "자재 미확약", "외주 납기 지남"),
    "생산현장": ("지금 할 작업", "반입 대기"),
    "출하": ("출하 대기 수주", "출하 지시", "인수 증빙 대기"),
    "자재구매": ("회신 기한 지남", "입고 지연"),
    "재무": ("미확정 정산", "월 마감"),
}
TAB_PAGES = {
    "/masterdata/items": ("status=draft", "incomplete=true"),
    "/masterdata/layouts": ("status=draft",),
    "/production/jobs": ("view=risk", "view=waiting"),
    "/purchase/orders": ("flag=overdue", "flag=draft"),
    "/purchase/receiving": ("late=true",),
    "/outsource/orders": ("status=sent", "flag=late"),
    "/shipping/shipments": ("status=confirmed", "flag=proof"),
}


def test_stats_for_every_menu_and_tab(v2: TestClient) -> None:
    for label, pills in MENU_LABELS.items():
        menu = ok(v2, f"/ui/stats/menu?m={label}")
        for p in pills:
            assert p in menu, (label, p)
    assert "/5</b>" in ok(v2, "/ui/stats/menu?m=재무")  # 마감 단계 n/5
    for href, filters in TAB_PAGES.items():
        assert "has-tab-stats" in ok(v2, href)
        assert 'class="tab-stat is-active"' in ok(v2, f"/ui/stats/tab?t={href}"), href
        for f in filters:
            ok(v2, f"{href}?{f}")  # 지표가 거는 필터를 목록이 받는다
            tab = ok(v2, f"/ui/stats/tab?t={href}&{f}")
            assert f'is-active" href="{href}?{f}"' in tab, (href, f)


def test_menu_stat_needs_its_own_permission(db: Session) -> None:
    from app.web.erp import stats

    only_os = stats.menu_stats(db, "생산관리", lambda p: p == "outsource.view")
    assert [s.label for s in only_os] == ["외주 납기 지남"]
    assert stats.menu_stats(db, "출하", lambda p: False) == []


def test_classic_lists_ignore_new_filters_by_default(classic: TestClient) -> None:
    # 새 필터는 선택값: classic 목록 주소는 그대로
    for href in ("/purchase/orders", "/purchase/receiving", "/outsource/orders"):
        assert "tab-stats" not in ok(classic, href)


def test_codes_detail_opens_in_panel(v2: TestClient, db: Session) -> None:
    """탭이 아닌 기준정보 목록(코드표)도 상세를 오른쪽 패널로 연다 (12/14).
    코드표 목록은 12/15부터 종류별 표에서 바로 고치므로 상세 링크는 없다 (주소는 그대로 열린다)."""
    from app.domain.masterdata.models import CodeValue
    from app.web.erp.masters.engine import ident

    cv = db.scalar(select(CodeValue))
    assert cv is not None
    key = ident(cv)
    lst = ok(v2, "/masterdata/codes")
    assert 'data-tab="/masterdata/codes"' in lst and "data-ui-back" not in lst
    assert "코드 추가" in lst
    panel = v2.get(f"/masterdata/codes/{key}", headers=PANEL)
    assert panel.status_code == 200 and "v2-shell" not in panel.text  # 패널 틀
    full = ok(v2, f"/masterdata/codes/{key}")
    assert 'href="/masterdata/codes" data-ui-back' in full and "data-ui-to-panel" in full
    # 탭인 목록은 그대로
    assert 'data-tab="/masterdata/items"' in ok(v2, "/masterdata/items")


def test_shared_screens_follow_last_menu(v2: TestClient) -> None:
    """설비·목형 대장은 기준정보에도 (12/17). 두 메뉴에 있으면 마지막으로 누른 대메뉴로 보인다."""
    md = ok(v2, "/masterdata/customers")
    for href in ("/masterdata/equipment", "/masterdata/assets"):
        assert f'class="tab" href="{href}"' in md
    page = ok(v2, "/masterdata/equipment")  # 기억 없음 → 앞 메뉴(기준정보)
    assert 'data-menu="기준정보">' in page
    v2.cookies.set("gp-menu", quote("생산관리"))
    page = ok(v2, "/masterdata/equipment")
    assert 'data-menu="생산관리">' in page
    assert 'class="tab is-active" href="/masterdata/equipment"' in page
    v2.cookies.set("gp-menu", quote("디자인"))
    assert 'data-menu="디자인">' in ok(v2, "/masterdata/assets")
    assert 'data-menu="기준정보">' in ok(v2, "/masterdata/equipment")  # 디자인엔 설비 없음
    v2.cookies.delete("gp-menu")


def test_design_register(v2: TestClient, db: Session) -> None:
    """디자인 대장: 품목마다 사용 중(최신 컨펌) 버전, 지난 버전 포함이면 예전 버전까지 (12/17)."""
    from app.domain.sales import design_dept as dept
    from app.domain.sales import service as sales
    from app.domain.sales.models import Design

    rows = dept.design_register(db)
    assert rows and all(r.current for r in rows)
    old = rows[0].design
    new = sales.new_design_version(db, old, "문구 수정")
    sales.send_proof(db, new)
    sales.reply_proof(db, new, "confirmed", replied_by="김담당")
    cur = {r.design.id for r in dept.design_register(db)}
    assert new.id in cur and old.id not in cur
    every = dept.design_register(db, show_all=True)
    assert {old.id, new.id} <= {r.design.id for r in every}
    assert [r.design.id for r in dept.design_register(db, q=old.item.code)] == [new.id]
    assert db.get(Design, old.id) is not None
    page = ok(v2, "/design/register")
    assert "디자인 대장" in page and new.code in page and old.code not in page
    assert old.code in ok(v2, "/design/register?view=all")


def test_hidden_menu_keeps_its_menu(v2: TestClient) -> None:
    """12/17 자재구매 › 전체는 탭에서 숨김. 지표·알림·발주서 링크로 열면 자재구매 안에서 열린다."""
    page = ok(v2, "/purchase/sheets")
    tabs = page.split('class="tabs v2-tabs"')[1].split("</nav>")[0]
    assert ">전체</a>" not in tabs and ">설비</a>" in tabs
    for url in ("/purchase/orders", "/purchase/receiving"):
        hidden = ok(v2, url)
        assert '<h1 class="page-title">자재구매</h1>' in hidden, url
        assert 'aria-label="전체 하위 메뉴"' not in hidden
