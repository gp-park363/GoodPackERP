"""디자인 의뢰 만들기는 영업에서 (12/28): 영업 › 디자인 의뢰(제품 고르기·디자인 담당자 요청),
디자인 화면(의뢰 목록)에는 의뢰 만들기 버튼이 없다."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from tests.service.test_masterdata_web import client, ok  # noqa: F401

pytestmark = pytest.mark.db


def test_design_request_from_sales_menu(client: TestClient, db: Session) -> None:  # noqa: F811
    page = ok(client, "/sales/orders")  # 영업 › 발주서 관리 (12/31 견적 관리에서 옮김)
    assert 'href="/sales/requests/new"' in page and "디자인 의뢰" in page
    listing = ok(client, "/sales/requests")
    assert "제품에서 의뢰</a>" not in listing  # 디자인 화면에는 만들기 없음
    form = ok(client, "/sales/requests/new")
    assert 'name="designer_id"' in form and "디자인 담당자 (요청)" in form
    assert 'name="items"' in form and "design_fee" not in form


def test_new_request_order_and_contact_pick(client: TestClient, db: Session) -> None:  # noqa: F811
    """고객 → 제품 → 고객 담당자(고객 정보의 담당에서 고르기) 순서, 비고는 2줄."""
    from sqlalchemy import select

    from app.domain.masterdata.demo import seed_demo
    from app.domain.masterdata.models import Customer, CustomerContact

    seed_demo(db)
    form = ok(client, "/sales/requests/new")
    assert form.index('name="customer_id"') < form.index('name="items"')
    assert form.index('name="items"') < form.index('id="contact-pick"')
    assert "고객을 먼저 골라요" in form and 'rows="2"' in form
    cust = db.scalars(select(Customer).order_by(Customer.id)).first()
    assert cust is not None
    part = ok(client, f"/sales/requests/new/contacts?customer_id={cust.code}")
    names = [c.name for c in db.scalars(select(CustomerContact).where(
        CustomerContact.customer_id == cust.id))]  # fmt: skip
    if names:
        assert '<select id="f-contact_name" class="input" name="contact_name">' in part
        assert all(f'value="{n}"' in part for n in names)
    for c in db.scalars(select(CustomerContact).where(CustomerContact.customer_id == cust.id)):
        db.delete(c)
    db.flush()
    empty = ok(client, f"/sales/requests/new/contacts?customer_id={cust.code}")
    assert "고객 정보에 담당이 없어요" in empty and f"/masterdata/customers/{cust.id}" in empty


def test_only_customer_products(client: TestClient, db: Session) -> None:  # noqa: F811
    """영업 화면의 제품 고르기는 그 고객의 제품만 (12/28)."""
    from sqlalchemy import select

    from app.domain.masterdata.demo import seed_demo
    from app.domain.masterdata.models import Item
    from app.domain.sales.demo import seed_sales_demo
    from app.domain.sales.models import SalesOrder

    seed_demo(db)
    seed_sales_demo(db)
    from app.domain.masterdata import service as md
    from app.domain.masterdata.models import Customer

    mine = db.scalars(select(Item).where(Item.category == "F", Item.is_active.is_(True))).first()
    assert mine is not None
    cust2 = Customer(code="09998", name="다른 고객")
    db.add(cust2)
    db.flush()
    other = md.create_item(
        db, "F", {"name": "다른 고객 박스", "customer_id": cust2.id, "procurement": "make"},
        allow_duplicate=True,
    )  # fmt: skip
    prods = list(db.scalars(select(Item).where(Item.category == "F", Item.is_active.is_(True))))
    part = ok(client, f"/sales/requests/new/contacts?customer_id={mine.customer.code}")
    assert 'id="product-pick" hx-swap-oob="true"' in part
    assert mine.code in part and other.code not in part
    form = ok(client, "/sales/requests/new")
    assert other.code not in form.split('id="product-pick"')[1].split("</div>")[0]  # 고객 전엔 비움
    o = (
        db.scalars(select(SalesOrder).where(SalesOrder.status == "draft")).first()
        or db.scalars(select(SalesOrder)).first()
    )
    assert o is not None
    page = ok(client, f"/sales/orders/{o.id}?tab=lines")
    foreign = [it.code for it in prods if it.customer_id != o.customer_id]
    assert not any(f'"{c}"' in page for c in foreign)


def test_design_menu_button_goes_to_sales_request(client: TestClient, db: Session) -> None:  # noqa: F811
    """디자인 작업 [디자인 의뢰] → 영업 › 디자인 의뢰 (디자인비 칸 없는 의뢰 양식)."""
    from app.domain.masterdata.demo import seed_demo

    seed_demo(db)
    page = ok(client, "/sales/designs")
    assert 'href="/sales/requests/new">디자인 의뢰</a>' in page
    r = client.get("/sales/designs/new?item=F001050002300", follow_redirects=False)
    assert (
        r.status_code == 303 and r.headers["location"] == "/sales/requests/new?item=F001050002300"
    )
    form = ok(client, "/sales/requests/new?item=F001050002300")
    assert 'value="F001050002300"' in form and "design_fee" not in form
    assert '<select id="f-contact_name" class="input" name="contact_name">' in form


def test_request_contact_default_and_others(client: TestClient, db: Session) -> None:  # noqa: F811
    """의뢰 고객 담당자: 기본은 업무가 디자인인 담당, 다른 담당도 목록에서 고른다 (12/28).
    datalist는 값이 차 있으면 다른 담당이 안 보여서 고르기 목록으로 바꿨다."""
    from sqlalchemy import select

    from app.domain.masterdata.demo import seed_demo
    from app.domain.masterdata.models import Item
    from app.domain.sales import request as rq

    seed_demo(db)
    box = db.scalar(select(Item).where(Item.code == "F001050002300"))
    assert box is not None
    req = rq.create_from_items(db, box.customer_id, [box.id])
    assert req.contact_name == "박디자인"  # 업무 디자인·목형
    page = ok(client, f"/sales/requests/{req.id}")
    sel = page[page.index('id="hd-contact_name"') :][:800]
    assert 'name="contact_name"' in sel and 'value="김담당"' in sel  # 다른 담당도
    assert 'value="박디자인" selected' in sel and "list=" not in sel
    r = client.post(
        f"/sales/requests/{req.id}", data={"contact_name": "김담당", "title": req.title or "x"}
    )
    assert r.status_code in (200, 303), r.text[-300:]
    db.refresh(req)
    assert req.contact_name == "김담당"
