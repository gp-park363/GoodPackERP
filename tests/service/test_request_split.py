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
from app.domain.masterdata.models import Item, Layout, Partner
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
    lay = sales.designate_quote_layout(db, q, [(a.id, 2, False), (b.id, 2, False)])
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

    # 목록은 종류마다 따로. 목형 의뢰 목록은 목형 작업으로 (12/25)
    r = client.get("/sales/requests/die", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/design/dies?tab=new"
    assert req.code not in ok(client, "/sales/requests")
    assert req.code not in ok(client, "/design/dies?tab=new")  # 작성 중은 아직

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

    # 목형 작업 화면(판)에서 칼사이즈 → 목형 발주 = 확정 (12/25)
    page = ok(client, f"/design/dies/plates/{ri.id}")
    assert f"/sales/requests/{req.id}/plates/{ri.id}/blank" in page
    box = _item(db, BOX)
    base_blank = box.blank_length
    r = client.post(
        f"/sales/requests/{req.id}/plates/{ri.id}/blank",
        data={"blank_length": "640", "blank_width": "480", "back": f"/design/dies/plates/{ri.id}"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"].startswith(f"/design/dies/plates/{ri.id}")
    assert lay.blank_confirmed_at is not None
    assert lay.blank_length == 640 and box.blank_length == base_blank  # 기준 판은 그대로
    # 판 대장에서 판 구성만 확정해도 목형이 없으면 의뢰는 작업 중
    r = client.post(f"/masterdata/layouts/{lay.id}/confirm", follow_redirects=False)
    assert r.status_code == 303 and lay.status == "confirmed" and req.status == "working"
    assert ri in [r.ri for r in design_dept.die_tab_rows(design_dept.die_rows(db), "working")]
    partner = db.scalar(select(Partner).where(Partner.code == "V0001"))
    assert partner is not None
    r = client.post(
        f"/design/dies/plates/{ri.id}/order",
        data={"partner_id": partner.code, "cost": "200000", "need": "modify"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and ri.die_need == "modify"
    assert req.status == "confirmed" and req.confirmed_at is not None and lay.locked_at is not None
    rows = design_dept.die_tab_rows(design_dept.die_rows(db), "waiting")
    assert ri in [r.ri for r in rows]  # 입고 대기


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


def test_quote_step4_request_stays_on_quote(
    client: TestClient,  # noqa: F811
    db: Session,
) -> None:
    """견적 ④에서 의뢰 (12/26): 의뢰 화면으로 가지 않고 결과만 팝업, 견적 ④를 새로 그린다."""
    import json

    seed_sales_demo(db)
    q, lay = _quote(db)
    page = ok(client, f"/sales/quotes/{q.id}?step=4")
    assert page.count('name="from_quote"') == 2 and 'hx-target="#quote-body"' in page
    hx = {"HX-Request": "true", "HX-Target": "quote-body"}
    r = client.post(
        f"/sales/requests/from-quote/{q.id}",
        data={"line": [str(ln.id) for ln in q.lines], "due_date": "2027-01-20", "from_quote": "1"},
        headers=hx,
        follow_redirects=False,
    )
    assert r.status_code == 200, r.text[:300]
    design = rq.active_request_of_quote(db, q.id)
    assert design is not None and design.status == "submitted"
    trig = json.loads(r.headers["HX-Trigger"])
    assert trig["popup"]["title"] == "디자인 의뢰를 요청했어요" and "toast" not in trig
    assert (
        trig["popup"]["href"] == f"/sales/requests/{design.id}"
        and design.code in (trig["popup"]["message"])
    )
    assert "· 의뢰 (디자인부)" in trig["popup"]["message"]  # 의뢰 상태가 되돌아가지 않는다
    db.expire_all()
    assert design.status == "submitted"
    assert "④ 디자인·목형 의뢰" in r.text and design.code in r.text  # 견적 ④ 그대로
    assert r.headers["HX-Replace-Url"].endswith("?step=4")
    r = client.post(
        f"/sales/requests/from-quote/{q.id}/die",
        data={"plate": str(lay.id), "due_date": "2027-01-20", "from_quote": "1"},
        headers=hx,
        follow_redirects=False,
    )
    assert r.status_code == 200
    assert json.loads(r.headers["HX-Trigger"])["popup"]["title"] == "목형 의뢰를 요청했어요"


def test_request_contact_from_customer(
    client: TestClient,  # noqa: F811
    db: Session,
) -> None:
    """고객 담당자는 고객 정보의 담당에서 (12/28): 업무가 디자인·목형인 담당이 기본."""
    from app.domain.masterdata.models import CustomerContact

    seed_sales_demo(db)
    q, lay = _quote(db)
    for c in db.scalars(
        select(CustomerContact).where(CustomerContact.customer_id == q.customer_id)
    ):
        db.delete(c)
    db.add(CustomerContact(customer_id=q.customer_id, name="가구매", duty="발주"))
    db.add(CustomerContact(customer_id=q.customer_id, name="나디자인", duty="디자인"))
    db.add(CustomerContact(customer_id=q.customer_id, name="다목형", duty="목형 담당"))
    db.flush()
    page = ok(client, f"/sales/quotes/{q.id}?step=4")
    # 고르기 목록 (12/28): 기본이 골라져 있고 다른 담당도 고른다
    rq_sel = page[page.index('id="rq-contact"') :].split("</select>")[0]
    mr_sel = page[page.index('id="mr-contact"') :].split("</select>")[0]
    assert 'value="나디자인" selected' in rq_sel and 'value="다목형"' in rq_sel
    assert 'value="다목형" selected' in mr_sel and 'value="나디자인"' in mr_sel
    assert '<option value="가구매">가구매 · 발주</option>' in page
    req = rq.create_from_quote(db, q, [ln.id for ln in q.lines], _due())  # 비워 두면
    assert req.contact_name == "나디자인"
    die_req = rq.create_die_from_quote(db, q, [lay.id], {**_due(), "contact_name": "직접 입력"})
    assert die_req.contact_name == "직접 입력"
    detail = ok(client, f"/sales/requests/{req.id}")
    assert 'list="hd-f-contact_name-list"' in detail or req.status != "draft"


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
    # 목형 작업 (12/25): 메뉴 = 목형 작업 · 목형 대장 · 목형 파일 · 목형 단가, 새 의뢰 탭에서 접수
    page = ok(die_c, "/design/dies?tab=new")
    assert 'href="/design/dies"' in page and 'href="/design/die-files"' in page
    assert 'href="/sales/requests/die"' not in page
    assert req.code in page and f'action="/sales/requests/{req.id}/accept"' in page
    assert "목형 의뢰" in ok(die_c, "/ui/stats/menu?m=디자인")
    # 상태는 목록 위 필터 (12/28), 처음 열면 새 의뢰가 있으니 새 의뢰
    first = ok(die_c, "/design/dies")
    assert 'is-active" href="/design/dies?tab=new"' in first and "입고 대기" in first
    r = die_c.post(
        f"/sales/requests/{req.id}/accept",
        data={"back": "/design/dies?tab=working"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"].startswith("/design/dies?tab=working")
    assert req.code in ok(die_c, "/design/dies?tab=working")
