"""v1.4 2단계: 품목 사양 차수 + 디자인 의뢰 (개정안 3.2·3.8)."""

from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401  모든 테이블 등록
from app.core import clock
from app.core.auth.service import create_user
from app.core.context import Actor, acting_as
from app.core.errors import BusinessError
from app.core.notify import Notification
from app.domain.masterdata import service as md
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Item
from app.domain.sales import request as rq
from app.domain.sales import service as svc
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Quote
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db

BOX, INSERT = "F001050002300", "I001050005100"


@pytest.fixture
def demo(db: Session) -> Session:
    seed_demo(db)
    seed_sales_demo(db)
    return db


def _item(db: Session, code: str) -> Item:
    item = db.scalar(select(Item).where(Item.code == code))
    assert item is not None
    return item


def _new_quote(db: Session) -> Quote:
    """작성 상태 견적: 박스 + 속지 두 줄."""
    box, insert = _item(db, BOX), _item(db, INSERT)
    q = svc.create_quote(db, {"customer_id": box.customer_id})
    svc.add_quote_line(db, q, box.id, tiers="1000, 3000")
    svc.add_quote_line(db, q, insert.id, tiers="2000")
    return q


def _due() -> dict[str, date]:
    return {"due_date": clock.today() + timedelta(days=20)}


def _line_of(q: Quote, code: str) -> int:
    return next(ln.id for ln in q.lines if ln.item.code == code)


# ================================================================ 사양 차수


def test_spec_revision_on_spec_change_only(demo: Session) -> None:
    box = _item(demo, BOX)
    if box.spec_rev == 0:  # 데모가 차수 없이 들어왔으면 1차부터
        md.record_spec(demo, box, None)
    start = box.spec_rev
    assert start >= 1
    md.update_item(demo, box, {"note": "메모만"})
    assert box.spec_rev == start  # 사양 아닌 칸은 차수를 올리지 않는다
    md.update_item(
        demo,
        box,
        {"length": (box.length or 0) + 5, "front_colors": 2},
        reason="고객이 크기 변경 요청",
        reason_kind="customer",
        owner="blank",  # 데모 박스는 판 구성 확정으로 칼사이즈 확정 → 목형실이 고친다
    )
    assert box.spec_rev == start + 1
    (latest, *_) = md.spec_revisions(demo, box.id)
    assert latest.rev_no == start + 1 and latest.reason_kind == "customer"
    assert set(latest.changes) >= {"length"}
    diff = md.spec_diff(demo, box.id, start, start + 1)
    fields = {f: impacts for f, _a, _b, impacts in diff}
    assert "length" in fields and "판 구성·목형" in fields["length"]
    assert list(fields) == [f for f in fields if f in md.spec_snapshot(box)]


# ================================================================ 의뢰 만들기


def test_request_from_quote_and_one_active_per_item(demo: Session) -> None:
    q = _new_quote(demo)
    req = rq.create_from_quote(demo, q, [_line_of(q, BOX)], {"title": "세트 박스", **_due()})
    assert req.quote_id == q.id and req.code.startswith("DR-")
    (ri,) = req.items
    assert ri.item.code == BOX and ri.est_qty == "1,000, 3,000" and ri.quote_line_id
    assert rq.requests_of_quote(demo, q.id) == [req]
    assert [ln.item.code for ln in rq.unlinked_quote_lines(demo, req)] == [INSERT]

    with pytest.raises(BusinessError, match="진행 중인 디자인 의뢰"):
        rq.create_from_quote(demo, q, [_line_of(q, BOX)])  # 견적 하나에 의뢰 하나
    with pytest.raises(BusinessError, match="진행 중인 의뢰"):
        rq.create_from_items(demo, q.customer_id, [_item(demo, BOX).id])
    with pytest.raises(BusinessError, match="견적에서 만든 의뢰"):
        rq.add_items(demo, req, [_item(demo, INSERT).id])  # 견적을 거쳐야 한다

    (added,) = rq.link_quote_lines(demo, req, [_line_of(q, INSERT)])
    assert added.item.code == INSERT and rq.unlinked_quote_lines(demo, req) == []
    with pytest.raises(BusinessError, match="이미 이 의뢰"):
        rq.link_quote_lines(demo, req, [_line_of(q, INSERT)])

    rq.stop(demo, req)
    other = rq.create_from_quote(demo, q, [_line_of(q, BOX)], _due())  # 중지하면 다시 의뢰
    assert other.status == "submitted"  # 견적에서 의뢰하면 바로 접수 대기 (12/15)


def test_request_from_products(demo: Session) -> None:
    box, insert = _item(demo, BOX), _item(demo, INSERT)
    req = rq.create_from_items(demo, box.customer_id, [box.id, box.id])  # 중복은 하나로
    assert req.quote_id is None and [ri.item_id for ri in req.items] == [box.id]
    rq.add_items(demo, req, [insert.id])
    assert len(req.items) == 2
    with pytest.raises(BusinessError, match="이미 이 의뢰"):
        rq.add_items(demo, req, [insert.id])
    with pytest.raises(BusinessError, match="견적과 연결되지 않은"):
        rq.link_quote_lines(demo, req, [1])
    rq.remove_item(demo, req, req.items[1])
    with pytest.raises(BusinessError, match="하나 이상"):
        rq.remove_item(demo, req, req.items[0])


# ================================================================ 흐름


def test_submit_accept_track_spec_changes(demo: Session) -> None:
    box = _item(demo, BOX)
    req = rq.create_from_items(demo, box.customer_id, [box.id])
    (ri,) = req.items

    assert "희망 납기를 넣어 주세요." in rq.missing_for_submit(demo, req)
    with pytest.raises(BusinessError, match="빠진 정보"):
        rq.submit(demo, req)
    rq.update_request(demo, req, _due())
    rq.update_request_item(demo, req, ri, {"req_layout": "gang"})
    assert any("예상 조" in m for m in rq.missing_for_submit(demo, req))
    with pytest.raises(BusinessError, match="1 이상"):
        rq.update_request_item(demo, req, ri, {"req_up": 0})
    rq.update_request_item(demo, req, ri, {"req_up": 4})
    assert rq.missing_for_submit(demo, req) == []

    rq.submit(demo, req)
    assert req.status == "submitted" and req.submitted_at is not None
    with pytest.raises(BusinessError, match="보완할 내용"):
        rq.return_request(demo, req, " ")
    rq.return_request(demo, req, "속지 크기 확인 필요")
    assert req.status == "returned" and req.return_reason
    with pytest.raises(BusinessError, match="상태에서는"):
        rq.finish(demo, req)  # 보완 요청 중에는 완료 못 함
    rq.update_request(demo, req, {"note": "속지 크기 확인함"})
    rq.submit(demo, req)
    assert req.return_reason is None

    with acting_as(Actor(user_id=None, label="test")):
        rq.accept(demo, req)
    assert req.status == "accepted" and ri.ack_rev == box.spec_rev and rq.unacked(req) == 0
    with pytest.raises(BusinessError, match="작성·보완"):
        rq.remove_item(demo, req, ri)  # 접수 뒤에는 빼지 못한다

    md.update_item(
        demo, box, {"height": (box.height or 0) + 10}, reason="높이 변경", owner="blank"
    )
    assert rq.item_unacked(ri) == 1 and rq.unacked(req) == 1
    assert rq.acknowledge(demo, req) == 1 and rq.unacked(req) == 0

    rq.finish(demo, req)
    assert req.status == "done"
    with pytest.raises(BusinessError, match="작성·보완"):
        rq.update_request(demo, req, {"note": "x"})


def test_spec_change_notifies_design(demo: Session) -> None:
    designer = create_user(demo, "designer-t", "디자이너", "test-password-1", roles=("design",))
    box = _item(demo, BOX)
    req = rq.create_from_items(demo, box.customer_id, [box.id], _due())
    rq.submit(demo, req)
    req.assignee_id = designer.id
    md.update_item(demo, box, {"front_colors": (box.front_colors or 0) + 1}, reason="도수 변경")
    notes = demo.scalars(
        select(Notification).where(
            Notification.entity == "design_request", Notification.entity_id == req.id
        )
    ).all()
    assert any("사양" in n.title and n.recipient_user_id == designer.id for n in notes)


def test_start_design_links_request(demo: Session) -> None:
    box = _item(demo, BOX)
    req = rq.create_from_items(demo, box.customer_id, [box.id], _due())
    (ri,) = req.items
    with pytest.raises(BusinessError, match="접수한 의뢰"):
        rq.start_design(demo, req, ri)
    rq.submit(demo, req)
    rq.accept(demo, req)
    d = rq.start_design(demo, req, ri)
    assert d.item_id == box.id and d.request_item_id == ri.id
    assert rq.start_design(demo, req, ri) is d  # 진행 중 버전은 다시 쓴다
    assert rq.designs_of(demo, req)[ri.id] == [d]


def test_lost_quote_and_due_soon(demo: Session) -> None:
    q = _new_quote(demo)
    req = rq.create_from_quote(demo, q, [_line_of(q, BOX)], _due())
    assert not rq.lost_quote(req) and not rq.due_soon(req)
    assert rq.due_soon(req, today=clock.today() + timedelta(days=15))
    q.status = "lost"
    assert rq.lost_quote(req)


# ================================================================ 화면


@pytest.fixture
def sales(client: TestClient, db: Session) -> TestClient:  # noqa: F811
    seed_sales_demo(db)
    return client


def test_request_screens(sales: TestClient, db: Session) -> None:
    q = _new_quote(db)
    req = rq.create_from_quote(db, q, [_line_of(q, BOX)], {"title": "화면 확인", **_due()})
    assert req.code in ok(sales, "/sales/requests")
    ok(sales, "/sales/requests?status=all")
    ok(sales, "/sales/requests/new")
    page = ok(sales, f"/sales/requests/{req.id}")
    assert BOX in page and "화면 확인" in page
    assert req.code in ok(sales, f"/sales/quotes/{q.id}?step=4")  # 견적 화면에 연결 의뢰
    box = _item(db, BOX)
    assert "사양 차수" in ok(sales, f"/masterdata/items/{box.id}")
    ok(sales, f"/masterdata/items/{box.id}?tab=spec")
    rq.accept(db, req)
    design = rq.start_design(db, req, req.items[0])
    page = ok(sales, f"/sales/designs/{design.id}")
    assert req.code in page and f"{box.spec_rev}차" in page  # 의뢰 링크 · 사양 차수
    assert design.code in ok(sales, f"/sales/requests/{req.id}")  # 의뢰 화면에 디자인 버전


def test_quote_layout_goes_to_request_with_box_and_print(
    demo: Session,
    client: TestClient,  # noqa: F811
) -> None:
    """견적에서 정한 판 구성은 디자인 의뢰에 연결되고(목형 > 판 구성), 의뢰 화면에 박스 규격·인쇄,
    판 구성 화면에 박스 규격·칼사이즈가 보인다 (12/15)."""
    q = _new_quote(demo)
    box_ln, ins_ln = _line_of(q, BOX), _line_of(q, INSERT)
    rows = [
        svc.ComposeRow(box_ln, 2, group="A"),
        svc.ComposeRow(ins_ln, 2, group="A"),
    ]
    (lay,) = svc.compose_quote(demo, q, rows)
    assert lay.request_id is None
    req = rq.create_from_quote(demo, q, [box_ln, ins_ln], {"title": "세트", **_due()})
    assert lay.request_id == req.id
    # 의뢰 뒤에 판 구성을 다시 묶어도 새 판 구성이 의뢰에 붙는다
    rows[1] = svc.ComposeRow(ins_ln, 3, group="A")
    (lay2,) = svc.compose_quote(demo, q, rows)
    assert lay2.id != lay.id and lay2.request_id == req.id

    box = _item(demo, BOX)
    brief = {r.label: r.value for r in md.item_brief(demo, box)}
    assert brief["박스 규격"] == f"{md.box_size_text(box)} mm" and "×" in brief["박스 규격"]
    assert "인쇄" in brief
    page = ok(client, f"/sales/requests/{req.id}")
    assert "박스 규격·인쇄" in page and md.box_size_text(box) in page
    assert lay2.code in page
    page = ok(client, f"/masterdata/layouts/{lay2.id}")
    assert "박스 규격(mm)" in page and "칼사이즈(mm)" in page and md.box_size_text(box) in page
    assert f"/sales/requests/{req.id}" in page
    page = ok(client, "/masterdata/layouts")
    assert lay2.code in page and md.box_size_text(box) in page


def test_solo_line_gets_single_layout_on_request(demo: Session) -> None:
    """독판 제품도 의뢰 때 독판 구성(임시)을 만든다. 견적 줄은 그대로 (12/15).
    기준 판 구성을 쓰는 제품은 그 판 구성을 의뢰 화면에 같이 보인다."""
    from app.domain.production import die

    q = _new_quote(demo)
    box_ln, ins_ln = _line_of(q, BOX), _line_of(q, INSERT)
    box = next(x for x in q.lines if x.id == box_ln)
    ins = next(x for x in q.lines if x.id == ins_ln)
    assert box.layout is not None and ins.layout is None  # 박스는 기준 판 구성, 속지는 독판
    before = (ins.layout_id, ins.up, ins.sheet_price)
    req = rq.create_from_quote(demo, q, [box_ln, ins_ln], _due())
    lays = die.summary_for_request(demo, req)["layouts"]
    assert box.layout in lays and box.layout.request_id != req.id  # 기준 판 구성은 보이기만
    (solo,) = [lay for lay in lays if lay.quote_id == q.id]
    assert solo.layout_type == "single" and solo.code_pending and solo.request_id == req.id
    assert [(ll.item_id, ll.up) for ll in solo.lines] == [(ins.item_id, ins.up)]
    ri = next(r for r in req.items if r.item_id == ins.item_id)
    assert (solo.sheet_length, solo.sheet_width) == (ri.req_sheet_length, ri.req_sheet_width)
    assert solo.liner_size == (ri.req_liner_length, ri.req_liner_width) == (788, 1091)
    assert (ins.layout_id, ins.up, ins.sheet_price) == before
    # 그대로 다시 계산하면 그 판 구성을 둔다
    svc.compose_quote(demo, q, [svc.ComposeRow(box_ln, box.up), svc.ComposeRow(ins_ln, ins.up)])
    assert solo.status != "stopped"
    assert solo in die.summary_for_request(demo, req)["layouts"]
    # 묶으면 독판 구성은 중지되고(의뢰 화면에서 빠짐) 묶은 합판이 의뢰에 붙는다
    rows = [svc.ComposeRow(box_ln, 2, group="A"), svc.ComposeRow(ins_ln, 2, group="A")]
    (grp,) = svc.compose_quote(demo, q, rows)
    assert solo.status == "stopped" and grp.request_id == req.id
    lays = die.summary_for_request(demo, req)["layouts"]
    assert grp in lays and solo not in lays


def test_one_active_request_per_quote(
    demo: Session,
    client: TestClient,  # noqa: F811
) -> None:
    """견적 하나에 진행 중 디자인 의뢰는 하나 (12/15). 더할 제품은 그 의뢰에 연결.
    의뢰 화면의 판 구성 요청은 조회만."""
    q = _new_quote(demo)
    req = rq.create_from_quote(demo, q, [_line_of(q, BOX)], _due())
    with pytest.raises(BusinessError, match="진행 중인 디자인 의뢰"):
        rq.create_from_quote(demo, q, [_line_of(q, INSERT)], _due())
    page = ok(client, f"/sales/quotes/{q.id}?step=4")
    assert f"/sales/requests/{req.id}/link" in page and f"{req.code}에 더하기" in page
    assert f"/sales/requests/from-quote/{q.id}" not in page
    rq.link_quote_lines(demo, req, [_line_of(q, INSERT)])
    assert "모두 의뢰에 들어 있어요" in ok(client, f"/sales/quotes/{q.id}?step=4")
    # 의뢰 화면: 판 구성 요청은 보기만
    page = ok(client, f"/sales/requests/{req.id}")
    assert "판 구성 요청 저장" not in page and "판 구성 요청" in page and "독판" in page
    r = client.post(f"/sales/requests/{req.id}/items/{req.items[0].id}", data={"req_up": "3"})
    assert r.status_code in (404, 405)
    # 중지하면 새로 의뢰할 수 있다
    rq.stop(demo, req)
    demo.flush()
    assert rq.create_from_quote(demo, q, [_line_of(q, BOX)], _due()).id != req.id
