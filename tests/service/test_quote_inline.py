"""견적 안에서 판·제품 넣기 (12/26 B): 기준정보 화면으로 가지 않는다.

- [+ 새 판 (새 제품)]: 계산에 필요한 칸만(제품명·박스 규격 + 판 정보). 견적품·견적 판으로
- 판 카드 [+ 제품]: 그 견적 판에 앉힌다(합판) · [판 사양 고치기]: 카드 안에서 저장하고 다시 계산
- [사양 바꾸기]: 기존 제품의 칸을 채운 양식 → 견적품(리비전 후보), 새 독판
- 넣기 검색 하나: 판이면 판째로, 제품이면 그 제품의 판으로
"""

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

pytestmark = pytest.mark.db
BOX = "F001050002300"
HX = {"HX-Request": "true", "HX-Target": "quote-body"}


def _item(db: Session, code: str) -> Item:
    it = db.scalar(select(Item).where(Item.code == code))
    assert it is not None
    return it


def _quote(db: Session) -> Quote:
    assert seed_sales_demo(db)
    return sales.create_quote(db, {"customer_id": _item(db, BOX).customer_id})


def test_new_plate_product_spec_and_seat_inside_quote(
    client: TestClient,  # noqa: F811
    db: Session,
) -> None:
    q = _quote(db)
    page = ok(client, f"/sales/quotes/{q.id}?step=2")
    assert f'hx-get="/sales/quotes/{q.id}/products/new"' in page
    assert "/masterdata/items/new?category=F" not in page  # 기준정보 등록 화면으로 가지 않는다
    form = client.get(f"/sales/quotes/{q.id}/products/new", headers=HX).text
    assert 'id="q-product-form"' in form and 'name="blank_length"' in form
    assert 'name="bundle_qty"' not in form and 'name="finish_design"' not in form  # 계산 칸만
    # 제품명 없으면 양식을 그대로 두고 알린다
    r = client.post(f"/sales/quotes/{q.id}/products", data={"length": "100"}, headers=HX)
    assert r.status_code == 422 and 'id="q-product-form"' in r.text and "제품명" in r.text
    r = client.post(
        f"/sales/quotes/{q.id}/products",
        data={
            "name": "견적 안 새 상자",
            "length": "200",
            "width": "150",
            "height": "80",
            "blank_length": "500",
            "blank_width": "400",
        },
        headers=HX,
    )
    assert r.status_code == 200, r.text[:300]
    db.refresh(q)
    (ln,) = q.lines
    lay = ln.layout
    assert ln.item.status == "quote" and ln.item.code == f"{q.code}-1"
    assert lay is not None and lay.quote_id == q.id and lay.blank_length == 500
    assert ln.item.size_text == "200×150×80"
    assert "200×150×80" in r.text and f"/sales/quotes/{q.id}/plates/{lay.id}/spec" in r.text
    # 판 사양 고치기: 카드 안 양식, 저장하면 같은 판 제품이 바뀌고 다시 계산
    spec = client.get(f"/sales/quotes/{q.id}/plates/{lay.id}/spec", headers=HX).text
    assert "판 사양 저장" in spec and 'name="front_colors"' in spec
    r = client.post(
        f"/sales/quotes/{q.id}/plates/{lay.id}/spec",
        data={"print_method": "offset", "front_colors": "4"},
        headers=HX,
    )
    assert r.status_code == 200, r.text[:300]
    db.refresh(lay)
    assert lay.front_colors == 4 and lay.print_method == "offset"
    # [+ 제품]: 그 판에 앉힌다 (판 칸은 판 것)
    form = client.get(f"/sales/quotes/{q.id}/products/new?plate={lay.id}", headers=HX).text
    assert 'name="plate_up"' in form and 'name="blank_length"' not in form
    r = client.post(
        f"/sales/quotes/{q.id}/products",
        data={"plate_id": str(lay.id), "name": "같은 판 속상자", "plate_up": "2"},
        headers=HX,
    )
    assert r.status_code == 200, r.text[:300]
    db.refresh(q)
    pad = q.lines[-1]
    assert pad.layout_id == lay.id and pad.up == 2 and lay.layout_type == "mixed"


def test_copy_spec_and_pick_inside_quote(client: TestClient, db: Session) -> None:  # noqa: F811
    q = _quote(db)
    box = _item(db, BOX)
    # 넣기 검색 하나: 제품 → 그 제품의 판으로
    r = client.post(f"/sales/quotes/{q.id}/pick", data={"pick": BOX}, headers=HX)
    assert r.status_code == 200, r.text[:300]
    db.refresh(q)
    assert [ln.item_id for ln in q.lines] == [box.id] and q.lines[0].layout_id == box.base_layout_id
    r = client.post(f"/sales/quotes/{q.id}/pick", data={"pick": "없는코드"}, headers=HX)
    assert r.status_code == 422
    # 사양 바꾸기: 기존 제품 칸을 채운 양식 → 견적품, 새 독판
    form = client.get(f"/sales/quotes/{q.id}/products/new?copy={BOX}", headers=HX).text
    assert f"{box.name} 사양 바꾸기" in form and f'value="{box.name}"' in form
    r = client.post(
        f"/sales/quotes/{q.id}/products",
        data={"copy_from": str(box.id), "name": box.name, "length": "999", "width": "1"},
        headers=HX,
    )
    assert r.status_code == 200, r.text[:300]
    db.refresh(q)
    new = q.lines[-1].item
    assert new.status == "quote" and new.revision_of_id == box.id and new.length == 999
    assert new.base_layout_id != box.base_layout_id
    # 판 넣기: 판에 앉은 제품이 판째로 (다른 견적에서)
    q2 = sales.create_quote(db, {"customer_id": box.customer_id})
    r = client.post(f"/sales/quotes/{q2.id}/pick", data={"pick": box.plate.code}, headers=HX)
    assert r.status_code == 200, r.text[:300]
    db.refresh(q2)
    assert q2.lines and all(ln.layout_id == box.base_layout_id for ln in q2.lines)
