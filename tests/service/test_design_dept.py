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


def test_v2_design_menu_three_levels(v2: TestClient) -> None:  # noqa: F811
    """3단 (기준정보 › 품목 › 분류처럼): 디자인 › 디자인·목형·출력 › 하위 메뉴, 디자인 전체 버튼."""
    page = ok(v2, "/design/dies")
    assert '<h1 class="page-title">디자인</h1>' in page
    tabs = page.split('aria-label="디자인 묶음"')[1].split("</nav>")[0]
    assert 'class="tab" href="/sales/requests">디자인</a>' in tabs  # 묶음 탭 = 첫 하위 메뉴로
    assert 'class="tab is-active" href="/masterdata/layouts" aria-current="true">목형</a>' in tabs
    assert 'class="tab" href="/design/output">출력</a>' in tabs
    sub = page.split('aria-label="목형 하위 메뉴"')[1].split("</nav>")[0]
    for href in ("/masterdata/layouts", "/design/blanks", "/masterdata/assets"):
        assert f'class="" href="{href}"' in sub
    assert 'class="is-active" href="/design/dies" aria-current="page">목형 발주</a>' in sub
    assert "/sales/requests" not in sub and "/design/output" not in sub
    assert 'href="/design">디자인 전체</a>' in page  # 탭이 아니라 버튼

    page = ok(v2, "/sales/requests")
    sub = page.split('aria-label="디자인 하위 메뉴"')[1].split("</nav>")[0]
    for label in ("디자인 의뢰", "디자인 버전", "디자인 검토", "인쇄 사양 확정"):
        assert f">{label}</a>" in sub
    assert 'class="tab is-active" href="/sales/requests" aria-current="true">디자인</a>' in page
    assert 'aria-label="출력 하위 메뉴"' in ok(v2, "/design/output")
    hub = ok(v2, "/design")
    for t in ("디자인실 업무", "목형실 업무", "출력실 업무", 'href="/design/dies"'):
        assert t in hub
    # 묶음이 없는 대메뉴는 그대로 2단
    md = ok(v2, "/masterdata/customers")
    assert "v2-subtabs" not in md and 'class="tab" href="/masterdata/items"' in md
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


def test_output_data_in_output_menu(client: TestClient, db: Session) -> None:  # noqa: F811
    """출력실 데이터·CIP는 디자인 정보가 아니라 디자인 › 출력 메뉴에서 관리 (12/14)."""
    from tests.service.test_master_bundle2 import _first_design, _layout

    assert seed_sales_demo(db)
    d, lay = _first_design(db), _layout(db)
    design_page = ok(client, f"/sales/designs/{d.id}")
    assert f'href="/design/output/{d.id}"' in design_page
    assert 'name="proof_no"' not in design_page and "/cip" not in design_page
    assert client.post(f"/sales/designs/{d.id}/output", data={"proof_no": "x"}).status_code in (
        404,
        405,
    )

    page = ok(client, f"/design/output/{d.id}")
    assert 'name="proof_no"' in page and f'value="{lay.id}"' in page
    r = client.post(
        f"/design/output/{d.id}",
        data={"proof_no": "P-2612-09", "spot_data": "PANTONE 186C"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and d.proof_no == "P-2612-09"
    r = client.post(
        f"/design/output/{d.id}/cip",
        data={"layout_id": str(lay.id), "data": "CIP3 A면"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "CIP3 A면" in ok(client, f"/design/output/{d.id}")
    assert f'href="/design/output/{d.id}"' in ok(client, "/design/output?view=all")
