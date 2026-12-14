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


def test_v2_menus_split_into_rooms(v2: TestClient) -> None:  # noqa: F811
    page = ok(v2, "/design/dies")
    assert '<h1 class="page-title">목형실</h1>' in page
    for href in ("/masterdata/layouts", "/design/blanks", "/masterdata/assets"):
        assert f'class="tab" href="{href}"' in page
    assert ">디자인실</span>" in page and ">출력실</span>" in page
    assert '<h1 class="page-title">디자인실</h1>' in ok(v2, "/sales/requests")
    md = ok(v2, "/masterdata/customers")
    assert 'class="tab" href="/masterdata/layouts"' not in md  # 기준정보에서 빠졌다


def test_die_room_role(client: TestClient, make_user) -> None:  # noqa: F811
    from tests.service.test_auth import login

    c = TestClient(client.app)
    login(c, make_user(roles=("design_die",)))
    assert c.get("/design/dies").status_code == 200
    assert c.get("/design/blanks").status_code == 200
    assert c.get("/masterdata/layouts").status_code == 200
