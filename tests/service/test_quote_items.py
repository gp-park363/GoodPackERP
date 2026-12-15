"""견적품 (12/15, 변경 검토 3.9): 코드 없이 견적, 수주 1차 확정 때 코드·품목 확정, 견적 합판."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core.errors import BusinessError
from app.domain.masterdata import service as md
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Item
from app.domain.sales import service as sales
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Quote
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처
from tests.service.test_product_form import _form_data

pytestmark = pytest.mark.db
BOX = "F001050002300"


def _box(db: Session) -> Item:
    it = db.scalar(select(Item).where(Item.code == BOX))
    assert it is not None
    return it


def _new_quote(db: Session) -> Quote:
    return sales.create_quote(db, {"customer_id": _box(db).customer_id})


def _quote_item(c: TestClient, db: Session, q: Quote, copy: str | None = None) -> Item:
    url = f"/masterdata/items/new?category=F&quote={q.id}" + (f"&copy={copy}" if copy else "")
    page = ok(c, url)
    assert f"견적 <strong>{q.code}</strong>" in page and "견적에 넣기" in page
    data = _form_data(page, "/masterdata/items/new")
    assert data["quote_id"] == str(q.id)
    if not copy:  # 새 제품: 사양을 넣는다 (박스 사양을 빌려 쓴다)
        src = _form_data(
            ok(c, f"/masterdata/items/new?category=F&copy={BOX}"), "/masterdata/items/new"
        )
        data = {**src, **{k: v for k, v in data.items() if v}}
        data.pop("copy_from", None)
        data["name"] = "견적 새 박스"
    r = c.post("/masterdata/items/new", data=data, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith(f"/sales/quotes/{q.id}")
    db.refresh(q)
    return q.lines[-1].item


def test_new_product_quote_item(client: TestClient, db: Session) -> None:  # noqa: F811
    assert seed_sales_demo(db)
    q = _new_quote(db)
    page = ok(client, f"/sales/quotes/{q.id}")
    assert "새 제품 (사양 입력)" in page and "기존 제품 사양 변경" in page
    it = _quote_item(client, db, q)
    assert it.status == "quote" and it.code == f"{q.code}-1" and it.serial is None
    assert it.revision_of_id is None and md.routing_lines(db, it.id)  # 사양으로 기본 공정
    assert q.lines[-1].tiers  # 넣고 바로 계산
    # 품목 목록에는 기본으로 안 보이고, 상태 '견적품'으로 고르면 보인다
    assert it.code not in ok(client, "/masterdata/items?category=F")
    assert it.code in ok(client, "/masterdata/items?category=F&status=quote")
    # 둘째 견적품은 -2
    it2 = _quote_item(client, db, q)
    assert it2.code == f"{q.code}-2"


def test_spec_change_quote_item(client: TestClient, db: Session) -> None:  # noqa: F811
    assert seed_sales_demo(db)
    box = _box(db)
    q = _new_quote(db)
    it = _quote_item(client, db, q, copy=BOX)
    assert it.status == "quote" and it.revision_of_id == box.id and it.name == box.name
    comps = [(c.child_item_id, c.qty) for c in md.components(db, box.id)]
    assert [(c.child_item_id, c.qty) for c in md.components(db, it.id)] == comps
    steps = [(ln.seq, ln.process_code) for ln in md.routing_lines(db, box.id)]
    assert [(ln.seq, ln.process_code) for ln in md.routing_lines(db, it.id)] == steps


def test_buy_product_must_be_registered(db: Session) -> None:
    assert seed_demo(db)
    box = _box(db)
    with pytest.raises(BusinessError, match="구매 품목은 견적에서"):
        md.create_item(
            db,
            "F",
            {"customer_id": box.customer_id, "name": "페트 박스", "procurement": "buy"},
            quote_code="QT-TEST",
        )


def test_lost_quote_deactivates_quote_items(client: TestClient, db: Session) -> None:  # noqa: F811
    assert seed_sales_demo(db)
    q = _new_quote(db)
    it = _quote_item(client, db, q)
    sales.transition_quote(db, q, "lost", "가격")
    assert it.is_active is False and db.get(Item, it.id) is not None  # 지우지 않는다
    sales.transition_quote(db, q, "reopen")
    assert it.is_active is True
