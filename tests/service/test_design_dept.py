"""디자인부 업무 (12/14): 디자인실·목형실·출력실 화면과 메뉴, 목형실 역할."""

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.masterdata.models import Item
from app.domain.sales.demo import seed_sales_demo
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처
from tests.service.test_ui_v2 import v2  # noqa: F401


def test_design_dept_screens_open(client: TestClient, db: Session) -> None:  # noqa: F811
    assert seed_sales_demo(db)
    for path in (
        "/design/print",
        "/design/print?view=all",
        "/design/blanks",
        "/design/blanks?view=all",
        "/design/dies",
        "/design/dies?view=all",
        "/design/output",
        "/design/output?view=all",
    ):
        ok(client, path)
    box = db.scalars(select(Item).where(Item.category == "F", Item.is_active.is_(True))).first()
    assert box is not None
    page = ok(client, f"/design/blanks/{box.id}")
    assert 'id="blank-spec"' in page and 'id="item-dies"' in page


def test_v2_design_menu_parts(v2: TestClient) -> None:  # noqa: F811
    """디자인 대메뉴 하나 (기준정보처럼): 하위 탭은 디자인·목형·출력 묶음, 디자인 전체 버튼."""
    page = ok(v2, "/design/dies")
    assert '<h1 class="page-title">디자인</h1>' in page
    for href in (
        "/sales/requests", "/sales/designs", "/sales/design-reviews", "/design/print",
        "/masterdata/layouts", "/design/blanks", "/masterdata/assets", "/design/output",
    ):  # fmt: skip
        assert f'class="tab" href="{href}"' in page
    for part in ("디자인", "목형", "출력"):
        assert f">{part}</span>" in page
    tabs = page.split('class="tabs v2-tabs"')[1].split("</nav>")[0]
    assert tabs.index(">디자인</span>") < tabs.index("/design/print") < tabs.index(">목형</span>")
    assert tabs.index(">목형</span>") < tabs.index("/design/dies") < tabs.index(">출력</span>")
    assert 'href="/design">디자인 전체</a>' in page  # 탭이 아니라 버튼
    assert ">디자인실</span>" not in page and ">목형실</span>" not in page
    assert '<h1 class="page-title">디자인</h1>' in ok(v2, "/sales/requests")
    hub = ok(v2, "/design")
    for t in ("디자인실 업무", "목형실 업무", "출력실 업무", 'href="/design/dies"'):
        assert t in hub
    md = ok(v2, "/masterdata/customers")
    assert 'class="tab" href="/masterdata/layouts"' not in md  # 기준정보에서 빠졌다


def test_classic_design_menu_parts(client: TestClient) -> None:  # noqa: F811
    from app.web.erp import ui

    client.cookies.set(ui.PREVIEW_COOKIE, "classic")
    page = ok(client, "/design/output")
    assert '<p class="nav-part">목형</p>' in page and 'href="/design/blanks"' in page


def test_die_room_role(client: TestClient, make_user) -> None:  # noqa: F811
    from tests.service.test_auth import login

    c = TestClient(client.app)
    login(c, make_user(roles=("design_die",)))
    assert c.get("/design/dies").status_code == 200
    assert c.get("/design/blanks").status_code == 200
    assert c.get("/masterdata/layouts").status_code == 200
