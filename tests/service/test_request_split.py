"""디자인·목형 의뢰 분리 (12/24): 디자인 의뢰(제품, 디자인부)·목형 의뢰(판, 목형실) 따로,
의뢰 → 접수 → 작업 → 확정. 목형 의뢰 확정 = 판마다 판 구성·칼사이즈 확정."""

from collections.abc import Callable
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core import clock
from app.core.auth.models import AppUser
from app.core.errors import BusinessError
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item, Layout
from app.domain.sales import design_dept
from app.domain.sales import request as rq
from app.domain.sales import service as sales
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Quote
from tests.service.test_masterdata_web import client, login_as, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db
BOX, INSERT = "F001050002300", "I001050005100"


def _item(db: Session, code: str) -> Item:
    it = db.scalar(select(Item).where(Item.code == code))
    assert it is not None
    return it


def _due() -> dict[str, date]:
    return {"due_date": clock.today() + timedelta(days=20)}


def _plate(db: Session) -> Layout:
    box = _item(db, BOX)
    return md.create_layout_from_items(
        db, box.customer_id or 0, [(box.id, 3)], include_components=False, name="분리 확인 판"
    )


def _quote(db: Session) -> tuple[Quote, Layout]:
    """박스·속지를 한 판(견적 판)으로 묶은 견적."""
    box, insert = _item(db, BOX), _item(db, INSERT)
    q = sales.create_quote(db, {"customer_id": box.customer_id})
    a = sales.add_quote_line(db, q, box.id, tiers="1000")
    b = sales.add_quote_line(db, q, insert.id, tiers="1000")
    rows = [sales.ComposeRow(a.id, 2, group="A"), sales.ComposeRow(b.id, 2, group="A")]
    (lay,) = sales.compose_quote(db, q, rows)
    return q, lay


def test_die_request_from_plate_to_confirmed(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    seed_sales_demo(db)
    die_user = make_user(roles=("design_die",))
    lay = _plate(db)
    page = ok(client, f"/masterdata/layouts/{lay.id}")
    assert f'action="/sales/requests/from-plate/{lay.id}"' in page  # 판 대장에서 목형 의뢰

    r = client.post(f"/sales/requests/from-plate/{lay.id}", follow_redirects=False)
    assert r.status_code == 303
    req = rq.active_die_request_of(db, lay.id)
    assert req is not None and req.kind == "die" and req.status == "draft"
    assert req.code.startswith("MR-") and lay.request_id == req.id
    (ri,) = req.items
    assert ri.item_id is None and ri.layout_id == lay.id and ri.die_need == "new"  # 목형 없음
    page = ok(client, f"/masterdata/layouts/{lay.id}")
    assert req.code in page and f"/sales/requests/from-plate/{lay.id}" not in page
    with pytest.raises(BusinessError, match="진행 중인 목형 의뢰"):
        rq.create_die_from_layouts(db, lay.customer_id, [lay.id])  # 판 하나에 진행 중 하나

    # 목록은 종류마다 따로
    assert req.code in ok(client, "/sales/requests/die")
    assert req.code not in ok(client, "/sales/requests")

    rq.update_request(db, req, _due())
    r = client.post(f"/sales/requests/{req.id}/submit", follow_redirects=False)
    assert r.status_code == 303 and req.status == "submitted"
    page = ok(client, f"/sales/requests/{req.id}")
    assert "의뢰 단계" in page and "목형 구분" in page and "목형실" in page
    assert die_user.id not in {i for i, _ in rq.designer_choices(db)}  # 담당 지정은 디자인만
    assert "designer_id" not in page and "목형 담당자" not in page
    with pytest.raises(BusinessError, match="보완 요청이 없어요"):
        rq.return_request(db, req, "칼선 확인")  # 보완 요청은 디자인 의뢰만 (답글 방식은 나중에)

    r = client.post(f"/sales/requests/{req.id}/accept", follow_redirects=False)  # 담당 지정 없이
    assert r.status_code == 303 and req.status == "accepted" and req.designer_id is None
    r = client.post(f"/sales/requests/{req.id}/items/{ri.id}", data={"die_need": "modify"})
    assert ri.die_need == "modify"
    r = client.post(f"/sales/requests/{req.id}/start", follow_redirects=False)
    assert r.status_code == 303 and req.status == "working" and req.started_at is not None

    # 작업 화면 안에서 판마다 칼사이즈·판 구성 확정 (12/24, 칼사이즈 확정 화면을 옮겼다)
    page = ok(client, f"/sales/requests/{req.id}")
    assert f"/sales/requests/{req.id}/plates/{ri.id}/blank" in page and "판 구성 확정" in page
    box = _item(db, BOX)
    base_blank = box.blank_length
    r = client.post(
        f"/sales/requests/{req.id}/plates/{ri.id}/blank",
        data={"blank_length": "640", "blank_width": "480"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and lay.blank_confirmed_at is not None
    assert lay.blank_length == 640 and box.blank_length == base_blank  # 기준 판은 그대로
    assert req.status == "working"  # 판 구성 확정 전
    r = client.post(
        f"/masterdata/layouts/{lay.id}/confirm",
        data={"next": f"/sales/requests/{req.id}"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"].startswith(f"/sales/requests/{req.id}")
    assert lay.blank_confirmed_at is not None
    assert req.status == "confirmed" and req.confirmed_at is not None
    board = design_dept.die_board(db)
    assert lay in board.to_order and board.plate_requests[lay.id] is req  # 목형 발주 대기


def test_quote_step4_two_requests(
    client: TestClient,  # noqa: F811
    db: Session,
) -> None:
    seed_sales_demo(db)
    q, lay = _quote(db)
    page = ok(client, f"/sales/quotes/{q.id}?step=4")
    assert "④ 디자인·목형 의뢰" in page and "목형 의뢰 요청" in page and "디자인 의뢰 요청" in page
    assert f"/sales/requests/from-quote/{q.id}/die" in page and "판 확정 전" in page

    design = rq.create_from_quote(db, q, [ln.id for ln in q.lines], _due())
    r = client.post(
        f"/sales/requests/from-quote/{q.id}/die",
        data={"plate": str(lay.id), "due_date": "2027-01-20"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    die_req = rq.active_request_of_quote(db, q.id, "die")
    assert die_req is not None and die_req.status == "submitted"  # 견적에서는 바로 의뢰
    assert rq.active_request_of_quote(db, q.id) is design  # 두 의뢰가 따로 진행
    assert rq.layouts_of(db, design) and lay in rq.layouts_of(db, die_req)
    with pytest.raises(BusinessError, match="진행 중인 목형 의뢰"):
        rq.create_die_from_quote(db, q, [lay.id], _due())
    page = ok(client, f"/sales/quotes/{q.id}?step=4")
    assert die_req.code in page and design.code in page and "모두 의뢰에 들어 있어요" in page


def test_die_menu_and_stats(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    seed_sales_demo(db)
    lay = _plate(db)
    req = rq.create_die_from_layouts(db, lay.customer_id, [lay.id], _due())
    rq.submit(db, req)
    db.commit()
    die_c = login_as(("design_die",), make_user)
    page = ok(die_c, "/sales/requests/die")
    assert 'href="/sales/requests/die"' in page and req.code in page
    assert "목형 의뢰 접수 대기" in ok(die_c, "/ui/stats/menu?m=디자인")
    tab = ok(die_c, "/ui/stats/tab?t=/sales/requests/die")
    assert 'href="/sales/requests/die?status=submitted"' in tab
