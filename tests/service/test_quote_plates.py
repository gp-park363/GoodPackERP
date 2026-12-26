"""견적 ② 판 카드 (12/25 판 대장 3단계): 판에 새 제품 앉히기, 기존 제품 앉히기, 기존 판 불러오기,
확정 판을 이 견적의 견적 판으로 복사."""

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.domain.masterdata.models import Item
from app.domain.sales import service as sales
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Quote
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처
from tests.service.test_product_form import _form_data
from tests.service.test_quote_items import _quote_item

pytestmark = pytest.mark.db
BOX, INSERT = "F001050002300", "I001050005100"
HX = {"HX-Request": "true", "HX-Target": "quote-body"}


def _item(db: Session, code: str) -> Item:
    it = db.scalar(select(Item).where(Item.code == code))
    assert it is not None
    return it


def _toast(r: object) -> str:
    return json.loads(r.headers["HX-Trigger"])["toast"]["message"]  # type: ignore[attr-defined]


def _quote(db: Session) -> Quote:
    assert seed_sales_demo(db)
    return sales.create_quote(db, {"customer_id": _item(db, BOX).customer_id})


def test_new_product_on_quote_plate(client: TestClient, db: Session) -> None:  # noqa: F811
    """판 카드 [제품 앉히기 › 새 제품]: 등록 양식에 그 견적 판이 골라져 있고,
    저장하면 같은 판(합판)."""
    q = _quote(db)
    main = _quote_item(client, db, q, copy=BOX)
    lay = main.plate
    assert lay is not None and lay.quote_id == q.id
    page = ok(client, f"/sales/quotes/{q.id}?step=2")
    # 12/26: 견적 안에서 여는 새 제품 양식 (기준정보 등록 화면도 그대로 쓸 수 있다)
    assert f"/sales/quotes/{q.id}/products/new?plate={lay.id}" in page
    page = ok(client, f"/masterdata/items/new?category=F&quote={q.id}&plate={lay.id}")
    assert "이 견적의 판에 앉히기" in page
    data = _form_data(page, "/masterdata/items/new")
    assert data["plate_mode"] == "existing" and data["plate_code"].startswith(lay.code)
    src = _form_data(
        ok(client, f"/masterdata/items/new?category=F&copy={BOX}"), "/masterdata/items/new"
    )
    data = {
        **src,
        **{k: v for k, v in data.items() if v},
        "name": "같은 판 새 패드",
        "plate_up": "2",
    }
    data.pop("copy_from", None)
    r = client.post("/masterdata/items/new", data=data, follow_redirects=False)
    assert r.status_code == 303, r.text[:400]
    db.refresh(q)
    pad = q.lines[-1]
    assert pad.item.status == "quote" and pad.layout_id == lay.id and pad.up == 2
    assert pad.item.base_layout_id == lay.id
    assert sorted(ll.up for ll in lay.lines) == [1, 2] and lay.layout_type == "mixed"
    first = next(ln for ln in q.lines if ln.item_id == main.id)
    assert first.allocation_ratio < 1  # 같은 판 제품끼리 원지 몫을 나눈다


def test_confirmed_plate_copy_seat_and_load(client: TestClient, db: Session) -> None:  # noqa: F811
    """확정 판은 보기만: 앉히기는 막고 [이 견적에서 새 판]으로 복사.
    [기존 판 불러오기]는 판 그대로."""
    q = _quote(db)
    box, insert = _item(db, BOX), _item(db, INSERT)
    plate = box.plate
    assert plate is not None and plate.status == "confirmed"
    # 기존 판 불러오기: 그 판에 앉은 제품이 판 그대로 들어온다 (같은 판 구성품은 본체 몫)
    page = ok(client, f"/sales/quotes/{q.id}?step=2")
    assert "판·제품 이름으로 검색" in page and plate.code in page  # 넣기 검색 하나 (12/26)
    r = client.post(
        f"/sales/quotes/{q.id}/plates/load", data={"plate_code": plate.code}, headers=HX
    )
    assert r.status_code == 200, r.text[:300]
    db.refresh(q)
    assert q.lines and all(ln.layout_id == plate.id for ln in q.lines)
    assert box.id in {ln.item_id for ln in q.lines}
    r = client.post(
        f"/sales/quotes/{q.id}/plates/load", data={"plate_code": plate.code}, headers=HX
    )
    assert r.status_code == 422 and "이미" in _toast(r)
    if insert.id not in {ln.item_id for ln in q.lines}:
        sales.add_quote_line(db, q, insert.id, plate.id)
    # 확정 판에는 앉히지 않는다
    r = client.post(
        f"/sales/quotes/{q.id}/plates/{plate.id}/seat", data={"item": INSERT, "up": "1"}, headers=HX
    )
    assert r.status_code == 422 and "고칠 수 없는 판" in _toast(r)
    # 이 견적에서 새 판: 견적 판으로 복사, 이 견적 줄만 옮기고 확정 판·기준 판은 그대로
    r = client.post(f"/sales/quotes/{q.id}/plates/{plate.id}/copy", headers=HX)
    assert r.status_code == 200, r.text[:300]
    db.refresh(q)
    (new,) = sales.quote_layouts(db, q)
    assert new.code == f"{q.code}-L1" and new.code_pending and new.status == "draft"
    assert {ll.item_id for ll in new.lines} == {ll.item_id for ll in plate.lines}
    assert new.sheet_item_id == plate.sheet_item_id and new.blank_confirmed_at is None
    assert all(ln.layout_id == new.id for ln in q.lines)
    assert plate.status == "confirmed" and box.base_layout_id == plate.id
    # 견적 줄을 뺐다가 다시 앉히면 조를 판에 반영한다
    ins_line = next(ln for ln in q.lines if ln.item_id == insert.id)
    client.post(f"/sales/quotes/{q.id}/lines/{ins_line.id}/delete", headers=HX)
    r = client.post(
        f"/sales/quotes/{q.id}/plates/{new.id}/seat", data={"item": INSERT, "up": "3"}, headers=HX
    )
    assert r.status_code == 200, r.text[:300]
    db.refresh(q)
    ins_line = next(ln for ln in q.lines if ln.item_id == insert.id)
    assert ins_line.layout_id == new.id and ins_line.up == 3
    assert insert.base_layout_id == plate.id  # 정식 제품의 기준 판은 그대로
