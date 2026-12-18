"""M2 화면: 견적·디자인·수주 화면이 열리고, 견적 → 컨펌 → 수주 확정 흐름이 화면으로 된다."""

import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.masterdata.models import Item
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Design, Quote, SalesOrder
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db


@pytest.fixture
def sales(client: TestClient, db: Session) -> TestClient:  # noqa: F811
    assert seed_sales_demo(db)
    return client


def _one[T](db: Session, model: type[T]) -> T:
    obj = db.scalar(select(model))
    assert obj is not None
    return obj


def test_sales_screens_open(sales: TestClient, db: Session) -> None:
    q, o = _one(db, Quote), _one(db, SalesOrder)
    d = db.scalar(select(Design).where(Design.code == "I001050005100-D01-00"))
    assert d is not None
    assert q.code in ok(sales, "/sales/quotes")
    page = ok(sales, f"/sales/quotes/{q.id}?step=3")
    assert "1,900" in page and "공정비 산출 근거" in page
    ok(sales, "/sales/quotes/new")
    designs = ok(sales, "/sales/designs?who=all")
    # 컨펌 대기만 (담당은 전체)
    assert "I001050005100-D01-00" in designs and "F001050002300-D01-00" not in designs
    assert "F001050002300-D01-00" in ok(sales, "/sales/designs?view=all&who=all")
    page = ok(sales, f"/sales/designs/{d.id}")
    assert "진행 현황" in page and "컨펌 기록" in page and "회신 기록" not in page
    ok(sales, "/sales/designs/new?item=F001050002300")
    listing = ok(sales, "/sales/orders")
    assert o.code in listing and "디자인 대기" in listing
    ok(sales, "/sales/orders/new")
    for tab in ("lines", "jobs", "check", "history"):
        ok(sales, f"/sales/orders/{o.id}?tab={tab}")
    check = sales.get(
        f"/sales/orders/{o.id}?tab=check", headers={"HX-Request": "true", "HX-Target": "tab"}
    ).text
    assert "<html" not in check and "컨펌 완료가 아니에요" in check
    jobs = ok(sales, f"/sales/orders/{o.id}?tab=jobs")
    assert "L00105001201" in jobs and "PP04" in jobs
    nav = ok(sales, "/sales/orders")
    assert 'href="/sales/quotes"' in nav  # 왼쪽 메뉴 열림 (M2)


def test_confirm_design_then_order(sales: TestClient, db: Session) -> None:
    """시나리오 9를 화면으로: 디자인 컨펌 전에도 1차 확정 → 속지 디자인 컨펌 → 납기 확정."""
    from tests.service.test_release import ready_specs

    ready_specs(db)  # 박스 인쇄 사양·칼사이즈, 속지 칼사이즈 확정 (12/18)
    o = _one(db, SalesOrder)
    r = sales.post(f"/sales/orders/{o.id}/confirm", follow_redirects=False)
    assert r.status_code == 303 and o.status == "confirmed"
    assert "디자인 미확정" in ok(sales, f"/sales/orders/{o.id}")

    d = db.scalar(select(Design).where(Design.code == "I001050005100-D01-00"))
    assert d is not None
    r = sales.post(
        f"/sales/designs/{d.id}/confirm",
        data={"confirmed_by_name": "김담당"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and d.status == "confirmed"

    box = next(ln for ln in o.lines if ln.parent_line_id is None)
    # 고객 컨펌만으로는 납기 확정 안 됨: 디자인실 디자인 확정(인쇄 사양 확정)까지 (12/18)
    assert sales.post(f"/sales/orders/{o.id}/lines/{box.id}/due-confirm").status_code == 422
    from app.domain.sales import service as svc

    svc.fix_design(db, d)
    r = sales.post(f"/sales/orders/{o.id}/lines/{box.id}/due-confirm")
    assert r.status_code == 200 and box.due_confirmed_at is not None


def test_quote_flow_by_form(sales: TestClient, db: Session) -> None:
    """새 견적 → 품목 넣기 → 단가 조정 → 제출 → 수주 전환."""
    cust = _one(db, Quote).customer
    r = sales.post("/sales/quotes/new", data={"customer_id": cust.code}, follow_redirects=False)
    assert r.status_code == 303
    qid = int(re.search(r"/sales/quotes/(\d+)", r.headers["location"]).group(1))  # type: ignore[union-attr]
    r = sales.post(
        f"/sales/quotes/{qid}/lines",
        data={"item_id": "F001050002300", "tiers": "2000 4000"},
        headers={"HX-Request": "true", "HX-Target": "quote-body"},
    )
    assert r.status_code == 200 and "4,000" in r.text
    q = db.get(Quote, qid)
    assert q is not None
    tier = q.lines[0].tiers[0]
    r = sales.post(
        f"/sales/quotes/{qid}/tiers/{tier.id}/price",
        data={"price": "350"},
        headers={"HX-Request": "true", "HX-Target": "quote-body"},
    )
    assert r.status_code == 200 and tier.amount == 700000
    assert sales.post(f"/sales/quotes/{qid}/send", follow_redirects=False).status_code == 303
    r = sales.post(
        f"/sales/quotes/{qid}/convert",
        data={f"tier-{q.lines[0].id}": str(tier.id)},
        follow_redirects=False,
    )
    assert r.status_code == 303 and "msg=converted" in r.headers["location"]
    order = db.scalar(select(SalesOrder).where(SalesOrder.quote_id == qid))
    assert order is not None
    box = next(ln for ln in order.lines if ln.demand_kind == "order")
    assert (int(box.qty), int(box.unit_price)) == (2000, 350)
    insert = db.scalar(select(Item).where(Item.code == "I001050005100"))
    assert any(ln.item_id == (insert.id if insert else 0) for ln in order.lines)
