"""화면 구성 v2 (12/14 확정, 기존 화면은 12/20 삭제).

왼쪽 대메뉴 → 제목 → 하위 탭, 신규는 팝업 틀, 상세는 오른쪽 패널 틀 (같은 주소·같은 템플릿).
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
    return client


def test_classic_is_gone(client: TestClient, db: Session) -> None:  # noqa: F811
    """예전 개인 쿠키나 회사 설정값이 남아 있어도 지금 화면으로 열린다."""
    db.add(setting.SettingRow(key="ui.shell", value="classic"))
    db.flush()
    client.cookies.set("gp-ui", "classic")
    page = ok(client, "/sales/orders")
    assert "v2-shell" in page and "기존 화면으로 보기" not in page
    settings = ok(client, "/admin/settings")
    assert "ui.shell" not in settings and "기존 화면" not in settings
    for href in ("/ui/preview", "/admin/settings/ui-shell"):
        assert client.post(href, data={"shell": "classic"}).status_code in (404, 405), href


def test_v2_shell_menu_title_tabs(v2: TestClient) -> None:
    page = ok(v2, "/sales/orders")
    assert "v2-shell theme-v2" in page and "v2.css" in page and "ui-v2.js" in page
    assert '<h1 class="page-title">영업</h1>' in page  # 제목 = 대메뉴
    assert 'class="tab" href="/sales/quotes"' in page  # 묶음 = 탭 (12/17 영업 묶음)
    assert 'class="" href="/sales/change-costs"' in page  # 묶음 안 하위 메뉴 (12/30 발주 관리)
    assert 'class="tab is-active" href="/sales/orders"' in page
    assert 'data-tab="/sales/orders"' in page  # 이 탭 아래 상세는 패널로
    # 부서별 대메뉴 (12/16), 기준정보의 전체·엑셀은 버튼
    for label in ("기준", "영업", "디자인", "목형", "출력", "생산", "공장", "출하", "관리", "경리"):
        assert f">{label}</span>" in page, label
    assert ">출하·원가<" not in page and ">원가</span>" not in page
    md = ok(v2, "/masterdata/customers")
    assert 'class="btn btn-secondary" href="/masterdata">기준 전체' in md
    assert 'class="tab" href="/masterdata/import"' not in md
    # 화면에 같은 이름 버튼(이 기준정보의 엑셀 등록)이 있으면 메뉴 버튼은 뺀다
    assert md.count(">엑셀 일괄 등록<") == 1
    # 품목 목록의 엑셀 일괄 등록도 다른 목록처럼 오른쪽 패널로 연다 (12/22)
    assert 'href="/masterdata/items-F/import" data-ui-panel>엑셀 일괄 등록' in ok(
        v2, "/masterdata/items?category=F"
    )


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
    # 디자인·목형·출력 (12/29 메뉴 나눔): 위에는 메뉴마다 의뢰·작업 하나, 나머지는 탭 줄 오른쪽
    for m, label in (("디자인", "디자인 의뢰"), ("목형", "칼선 의뢰"), ("출력", "오늘 소부")):
        menu = ok(v2, f"/ui/stats/menu?m={m}")
        assert menu.count("stat-pill") == 1 and label in menu, m
        assert "컨펌 대기" not in menu and "판 확정 대기" not in menu
    sent = db.scalar(select(func.count()).select_from(Design).where(Design.status == "sent"))
    assert f"컨펌 대기 <b>{sent}</b>" in ok(v2, "/sales/designs?who=all")  # 목록 위 필터
    assert "목형비 결정" in ok(v2, "/ui/stats/tab?t=/design/dies")  # 12/28 칼선 대장 1단계
    assert "오늘까지 소부" in ok(v2, "/ui/stats/tab?t=/production/plates")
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
    designs = ok(v2, "/sales/designs?tab=sent&who=all")
    assert 'is-active" href="/sales/designs?tab=sent&amp;who=all"' in designs
    assert "새 의뢰" in designs and "확정 대기" in designs
    assert "확정 대기" not in ok(v2, "/ui/stats/tab?t=/sales/designs&tab=sent&who=all")
    # 디자인 목록 상태 필터 (탭 지표에서 누를 때)
    assert ok(v2, "/sales/designs?tab=all&status=revision")
    # 지표가 없는 대메뉴·탭, 모르는 값
    assert "stat-pill" not in ok(v2, "/ui/stats/menu?m=시스템")
    assert "tab-stat" not in ok(v2, "/ui/stats/tab?t=/nope")
    assert "menu-stats" not in ok(v2, "/admin/users")


def test_stats_respect_permission(client: TestClient, make_user) -> None:  # noqa: F811
    from tests.service.test_auth import login

    c = TestClient(client.app)
    login(c, make_user(roles=()))  # 권한 없는 사용자
    assert "stat-pill" not in c.get("/ui/stats/menu?m=영업").text
    assert "tab-stat" not in c.get("/ui/stats/tab?t=/sales/orders").text


MENU_LABELS = {
    "기준": ("미완 품목",),
    "디자인": ("디자인 의뢰",),
    "목형": ("칼선 의뢰",),
    "출력": ("오늘 소부",),
    "생산": ("납기 위험 Job", "계획 대기", "자재 미확약", "외주 납기 지남"),
    "공장": ("지금 할 작업", "반입 대기"),
    "출하": ("출하 대기 고객 발주", "출하 지시", "인수 증빙 대기"),
    "관리": ("회신 기한 지남", "입고 지연"),
    "경리": ("미확정 정산", "월 마감"),
}
TAB_PAGES = {
    "/masterdata/items": ("use=off", "incomplete=true"),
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
    assert "/5</b>" in ok(v2, "/ui/stats/menu?m=경리")  # 마감 단계 n/5
    for href, filters in TAB_PAGES.items():
        assert "has-tab-stats" in ok(v2, href)
        assert 'class="tab-stat is-active"' in ok(v2, f"/ui/stats/tab?t={href}"), href
        for f in filters:
            ok(v2, f"{href}?{f}")  # 지표가 거는 필터를 목록이 받는다
            tab = ok(v2, f"/ui/stats/tab?t={href}&{f}")
            assert f'is-active" href="{href}?{f}"' in tab, (href, f)


def test_menu_stat_needs_its_own_permission(db: Session) -> None:
    from app.web.erp import stats

    only_os = stats.menu_stats(db, "생산", lambda p: p == "outsource.view")
    assert [s.label for s in only_os] == ["외주 납기 지남"]
    assert stats.menu_stats(db, "출하", lambda p: False) == []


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
    assert 'data-menu="기준">' in page
    v2.cookies.set("gp-menu", quote("생산"))
    page = ok(v2, "/masterdata/equipment")
    assert 'data-menu="생산">' in page
    assert 'class="tab is-active" href="/masterdata/equipment"' in page
    v2.cookies.set("gp-menu", quote("목형"))
    assert 'data-menu="목형">' in ok(v2, "/masterdata/assets")
    assert 'data-menu="기준">' in ok(v2, "/masterdata/equipment")  # 목형엔 설비 없음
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
    """12/17 관리(예전 자재구매) › 전체는 탭에서 숨김. 지표·알림 링크로 열면 관리 안에서."""
    page = ok(v2, "/purchase/subs")
    tabs = page.split('class="tabs v2-tabs"')[1].split("</nav>")[0]
    assert ">전체</a>" not in tabs and ">설비</a>" in tabs
    # 원지·원단은 생산관리 안 묶음 (12/23)
    sheets = ok(v2, "/purchase/sheets/stock")
    assert '<h1 class="page-title">생산</h1>' in sheets
    assert 'aria-label="원지·원단 하위 메뉴"' in sheets
    for url in ("/purchase/orders", "/purchase/receiving"):
        hidden = ok(v2, url)
        assert '<h1 class="page-title">관리</h1>' in hidden, url
        assert 'aria-label="전체 하위 메뉴"' not in hidden


def test_phone_bottom_menu(v2: TestClient) -> None:
    """휴대폰 아래쪽 메뉴 (12/21): 지금 화면 표시, 재공·반입은 두 화면을 묶는다."""

    def bottom(path: str) -> str:
        page = ok(v2, path)
        return page.split('class="v2-bottomnav"')[1].split("</nav>")[0]

    assert 'is-active" href="/progress"' in bottom("/progress")
    assert 'is-active" href="/mes"' in bottom("/mes")
    assert 'is-active" href="/mes/wip"' in bottom("/mes/moves")
    assert "is-active" not in bottom("/sales/orders") and "전체</button>" in bottom("/sales/orders")


def test_phone_note(v2: TestClient) -> None:
    """휴대폰 안내 (4단계): 조회·현장 화면은 한 줄, PC용 화면은 「PC에서 작업하세요」.
    보이고 숨기는 것은 v2-mobile.css가 한다 (tests/e2e/test_responsive.py)."""
    for path in ("/progress", "/sales/orders", "/production/jobs", "/stock", "/mes"):
        assert "PC에서 작업하세요" not in ok(v2, path), path
    for path in ("/sales/orders/new", "/sales/quotes", "/production/plan", "/masterdata/layouts"):
        assert "PC에서 작업하세요" in ok(v2, path), path
