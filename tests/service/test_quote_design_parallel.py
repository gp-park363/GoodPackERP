"""견적과 디자인 의뢰를 함께 진행할 때 서로 알리기 (12/16).

1 견적 머리에 디자인 상태, 2 디자인 확정으로 인쇄 사양이 바뀌면 영업에게 → 제출 견적은 새 차수,
3 디자인 확정 전 견적서 단서 문구, 4 실주하면 디자인 담당에게 중지 여부,
시스템 관리자는 담당 목록에서 빠짐.
"""

from collections.abc import Callable
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core.auth.models import AppUser
from app.core.notify import Notification
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Item
from app.domain.sales import request as rq
from app.domain.sales import service as svc
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Design, Quote
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db
BOX = "F001050002300"


def _quote_with_design(
    db: Session, designer: AppUser, *, no_base_layout: bool = False
) -> tuple[Quote, Design]:
    seed_demo(db)
    seed_sales_demo(db)
    for d in db.scalars(select(Design)):
        d.status = "stopped"
    box = db.scalar(select(Item).where(Item.code == BOX))
    assert box is not None
    q = svc.create_quote(db, {"customer_id": box.customer_id})
    svc.add_quote_line(db, q, box.id, tiers="1000")
    if no_base_layout:  # 견적 ②에서 따로 판 구성(독판, 임시 코드)을 지정 → 의뢰에 붙는다
        svc.designate_quote_layout(db, q, [(q.lines[0].id, 1, False)])
    req = rq.create_from_quote(db, q, [q.lines[0].id], {"due_date": q.valid_until})
    (d,) = rq.accept_and_start(db, req, designer.id)
    return q, d


def test_sysadmin_is_not_a_designer(db: Session, make_user: Callable[..., AppUser]) -> None:
    admin = make_user(roles=("sysadmin",))
    designer = make_user(roles=("design",))
    both = make_user(roles=("sysadmin", "design"))
    ids = {i for i, _ in rq.designer_choices(db)}
    assert admin.id not in ids and designer.id in ids and both.id in ids


def test_quote_shows_design_status_and_caveat(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    q, d = _quote_with_design(db, make_user(roles=("design",)))
    assert svc.designs_of_quote(db, q) == [d]
    assert svc.quote_of_design(db, d) == q
    page = ok(client, f"/sales/quotes/{q.id}")
    assert f'href="/sales/designs/{d.id}"' in page and "접수" in page
    doc = ok(client, f"/sales/quotes/{q.id}/document")
    assert "디자인 확정 때 바뀔 수 있어요" in doc
    assert q.code in ok(client, f"/sales/designs/{d.id}")


def test_fix_changes_print_spec_tells_sales(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    q, d = _quote_with_design(db, make_user(roles=("design",)))
    svc.transition_quote(db, q, "send")
    q.created_by = make_user(roles=("sales",)).id
    d.front_colors = (d.item.front_colors or 0) + 1  # 디자인에서 도수가 바뀜
    d.status = "confirmed"
    svc.fix_design(db, d, Decimal(100000))
    db.refresh(d.item)
    assert any("인쇄 사양이 바뀌었어요" in lg.content for lg in q.logs)
    n = db.scalar(select(Notification).where(Notification.kind == "quote.spec_changed"))
    assert n is not None and n.recipient_user_id == q.created_by and "새 차수" in (n.body or "")
    assert any("제출 뒤 기준이 바뀌었어요" in w for w in svc.quote_warnings(db, q))
    page = ok(client, f"/sales/quotes/{q.id}?step=3")
    assert "제출 뒤 기준이 바뀌었어요" in page
    # 확정됐으니 견적서 단서는 없다
    assert "디자인 확정 때 바뀔 수 있어요" not in ok(client, f"/sales/quotes/{q.id}/document")


def test_lost_quote_asks_designer_to_stop(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    designer = make_user(roles=("design",))
    q, d = _quote_with_design(db, designer)
    svc.transition_quote(db, q, "lost", "단가", lost_kind="price")
    assert any("실주" in lg.content for lg in d.logs)
    n = db.scalar(select(Notification).where(Notification.kind == "design.quote_lost"))
    assert n is not None and n.recipient_user_id == designer.id
    page = ok(client, f"/sales/designs/{d.id}")
    assert "디자인 작업을 중지할지 정해 주세요" in page


def test_designer_saves_fee_while_working(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    """작업 시작 뒤 디자인이 사양·컨펌·디자인비를 남긴다 (12/16). 청구는 영업 준비비."""
    from tests.service.test_masterdata_web import login_as

    designer = make_user(roles=("design",))
    _q, d = _quote_with_design(db, designer)
    svc.transition_design(db, d, "start")
    c = login_as(("design",), lambda roles: designer)  # 지정된 담당자 (12/28)
    page = c.get(f"/sales/designs/{d.id}").text
    assert 'name="design_fee"' in page and "컨펌 기록" in page
    # 디자인비는 디자인비 카드 한 곳에서만 (12/28): 확정 양식에 같은 칸이 없다
    assert page.count('name="design_fee"') == 1
    r = c.post(f"/sales/designs/{d.id}/fee", data={"design_fee": "150000"})
    assert r.status_code == 200, r.text[:300]
    db.refresh(d)
    assert d.design_fee == Decimal(150000)
    r = c.post(f"/sales/designs/{d.id}", data={"source": "inhouse", "front_colors": "4"})
    assert r.status_code == 200
    db.refresh(d)
    assert d.front_colors == 4
    # 청구 금액·방식은 영업이 견적·수주 준비비에서 (12/24): 디자인비 금액은 디자인만
    sales = login_as(("sales",), make_user)
    assert sales.post(f"/sales/designs/{d.id}/fee", data={"design_fee": "1"}).status_code == 403
    # 담당자 아닌 디자이너는 보기만, 디자인리더는 처리 (12/28)
    other = login_as(("design",), make_user)
    view = other.get(f"/sales/designs/{d.id}").text
    assert "디자인리더만 고치고 기록해요" in view and 'name="design_fee"' not in view
    assert other.post(f"/sales/designs/{d.id}/fee", data={"design_fee": "1"}).status_code == 403
    assert other.post(f"/sales/designs/{d.id}", data={"front_colors": "1"}).status_code == 403
    lead = login_as(("design_lead",), make_user)
    r = lead.post(f"/sales/designs/{d.id}/fee", data={"design_fee": "160000"})
    assert r.status_code == 200, r.text[:300]
    db.refresh(d)
    assert d.design_fee == Decimal(160000)


def test_order_line_without_design_goes_to_request(
    client: TestClient,  # noqa: F811
    db: Session,
) -> None:
    """수주 품목 '디자인 없음' → 디자인 의뢰 (12/16): 고객·제품·납기를 채워 연다.
    의뢰가 진행 중이면 그 의뢰를 보여 준다. 컨펌되면 디자인이 수주 줄에 붙는다 (기존)."""
    seed_demo(db)
    seed_sales_demo(db)
    for d in db.scalars(select(Design)):
        d.status = "stopped"
    box = db.scalar(select(Item).where(Item.code == BOX))
    assert box is not None
    o = svc.create_order(db, {"customer_id": box.customer_id})
    ln = svc.add_order_line(db, o, {"item_id": box.id, "qty": Decimal(1000)})
    assert ln.design_id is None
    page = ok(client, f"/sales/orders/{o.id}")
    url = f"/sales/requests/new?order={o.id}&amp;item={box.code}"
    assert url in page and "디자인 없음 · 의뢰" in page
    new = ok(client, url.replace("&amp;", "&"))
    assert box.code in new and o.customer.code in new and f"수주 {o.code}" in new
    req = rq.create_from_items(db, box.customer_id, [box.id], {})
    page = ok(client, f"/sales/orders/{o.id}")
    assert f"/sales/requests/{req.id}" in page and url not in page  # 구성품 줄은 따로


def test_request_layout_goes_to_order(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    """견적에서 지정한 판은 목형 의뢰에 붙는다 (12/24 분리) → 수주 전환 때 가져오고,
    목형실 확정 때 판 구성 없는 수주 줄에도 붙인다 (12/16)."""
    from datetime import timedelta

    from app.core import clock
    from app.domain.masterdata import service as md
    from app.domain.masterdata.models import Layout

    q, _d = _quote_with_design(db, make_user(roles=("design",)), no_base_layout=True)
    ln = q.lines[0]
    assert db.scalar(select(Layout).where(Layout.request_id.is_not(None))) is None
    lay = ln.layout
    assert lay is not None and lay.quote_id == q.id  # 견적 판 (12/24 판 먼저 구조)
    rq.create_die_from_quote(db, q, [lay.id], {"due_date": clock.today() + timedelta(9)})
    assert lay.request_id is not None
    assert lay.status == "draft"
    assert svc.request_layout_id(db, q, ln.item_id) == lay.id
    order = svc.quote_to_order(db, q, {ln.id: ln.tiers[0].id})
    top = next(x for x in order.lines if x.item_id == ln.item_id)
    assert top.layout_id == lay.id
    top.layout_id = None  # 예전 수주: 판 구성 없이 들어온 줄
    db.flush()
    md.confirm_layout(db, lay)
    db.refresh(top)
    assert top.layout_id == lay.id
