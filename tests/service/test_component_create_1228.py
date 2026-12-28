"""구성품 만들기 (12/28): 완제품에 구성품을 넣을 때 새 제작 구성품(패드·속지)도 바로 만든다.

- 같은 판: 제품의 판에 조 수만큼 앉는다 (판 정보·판 공정은 그 판 것, 원가는 판 배부 몫)
- 새 판: 넣은 판 정보로 독판, 판 공정은 사양으로, 만드는 원가는 구성비에 더한다
- 견적 ②와 품목 구성품 탭 둘 다. 혼자 앉은 작성 중 독판 구성품은 품목 화면에서 공정을 고친다
"""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item
from app.domain.sales import request as req_svc
from app.domain.sales import service as sales
from app.web.erp.masters.engine import display_value
from app.web.erp.routers.quotes import _product_fields
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처
from tests.service.test_quote_inline import BOX, HX, _item, _quote

pytestmark = pytest.mark.db
INSERT = "I001050005100"  # 데모 패드 (판 정보를 빌려 쓴다)


def _plate_data(db: Session, src: Item) -> dict[str, Any]:
    return {
        f.name: display_value(db, f, getattr(src, f.name, None))
        for f in _product_fields(True, "I")
        if f.name not in ("name", "length", "width", "height")
    }


def test_quote_new_component_same_and_new_plate(client: TestClient, db: Session) -> None:  # noqa: F811
    q = _quote(db)
    r = client.post(
        f"/sales/quotes/{q.id}/products",
        data={"name": "견적 세트 박스", "length": "200", "width": "150", "height": "80",
              **_plate_data(db, _item(db, BOX))},
        headers=HX,
    )  # fmt: skip
    assert r.status_code == 200, r.text[:300]
    db.refresh(q)
    (line,) = q.lines
    lay = line.layout
    assert lay is not None
    page = ok(client, f"/sales/quotes/{q.id}?step=2")
    assert f"/lines/{line.id}/components/new?plate=same" in page
    assert f"/lines/{line.id}/components/new?plate=new" in page

    # 같은 판: 판 칸 없이 조 수, 개수·포장 방식
    form = client.get(f"/sales/quotes/{q.id}/lines/{line.id}/components/new", headers=HX).text
    assert "새 구성품 · 같은 판" in form and 'name="plate_up"' in form
    assert 'name="blank_length"' not in form and 'name="comp_qty"' in form
    r = client.post(
        f"/sales/quotes/{q.id}/lines/{line.id}/components/new",
        data={"plate_id": str(lay.id), "name": "세트 패드", "plate_up": "2", "comp_qty": "2"},
        headers=HX,
    )
    assert r.status_code == 200, r.text[:300]
    pad = next(c for c in md.components(db, line.item_id) if c.child.name == "세트 패드")
    assert pad.child.status == "quote" and pad.child.category == "I"
    assert pad.supply == "same_sheet" and pad.qty == 2
    db.refresh(lay)
    assert {(ll.item_id, ll.up) for ll in lay.lines} >= {(pad.child_item_id, 2)}

    # 새 판: 판 정보 칸이 있고, 판 공정이 생기고, 만드는 원가가 구성비에 더해진다
    before = {t.qty: t.component_cost for t in line.tiers}
    form = client.get(
        f"/sales/quotes/{q.id}/lines/{line.id}/components/new?plate=new", headers=HX
    ).text
    assert "새 판 (따로 찍음)" in form and 'name="blank_length"' in form
    r = client.post(
        f"/sales/quotes/{q.id}/lines/{line.id}/components/new",
        data={"name": "따로 찍는 속지", "comp_qty": "1", "comp_packing": "separate",
              **_plate_data(db, _item(db, INSERT))},
        headers=HX,
    )  # fmt: skip
    assert r.status_code == 200, r.text[:300]
    sep = next(c for c in md.components(db, line.item_id) if c.child.name == "따로 찍는 속지")
    own = sep.child.plate
    assert own is not None and own.id != lay.id and sep.supply == "make"
    assert md.plate_routing_lines(db, own.id)  # 판 정보로 판 공정
    db.refresh(line)
    for t in line.tiers:
        assert t.component_cost > before[t.qty]  # 따로 찍는 원가
    assert own in req_svc.quote_plates(q)  # 목형 의뢰 대상에도
    assert "별도 생산" in r.text

    # 빼면 구성품 견적품은 쓰지 않고 그 판도 중지
    r = client.post(f"/sales/quotes/{q.id}/lines/{line.id}/components/{sep.id}/delete", headers=HX)
    assert r.status_code == 200
    db.refresh(sep.child)
    db.refresh(own)
    assert not sep.child.is_active and own.status == "stopped"
    db.refresh(line)
    assert {t.qty: t.component_cost for t in line.tiers} == before

    # 수주 1차 확정 때 구성품 견적품에도 정식 코드
    o = sales.quote_to_order(db, q, {line.id: line.tiers[0].id})
    assert any(ln.item_id == pad.child_item_id for ln in o.lines)  # 구성품 라인으로 따라온다
    sales.confirm_order(db, o)
    child = db.get(Item, pad.child_item_id)
    assert child is not None and child.status == "confirmed"
    assert not child.code.startswith(q.code) and child.code.startswith("I")


def test_item_tab_new_component(client: TestClient, db: Session) -> None:  # noqa: F811
    from app.domain.masterdata.demo import seed_demo

    seed_demo(db)
    box = md.create_item(
        db,
        "F",
        {"name": "구성품 시험 박스", "customer_id": _item(db, BOX).customer_id},
        allow_duplicate=True,
    )
    page = ok(client, f"/masterdata/items/{box.id}?tab=components")
    assert f"/masterdata/items/new?category=I&amp;parent={box.id}&amp;plate=new" in page
    form = ok(client, f"/masterdata/items/new?category=I&parent={box.id}&plate=same")
    assert f"{box.name}에 넣기" in form and 'name="comp_qty"' in form
    if box.plate is not None:
        assert box.plate.code in form  # 같은 판이 골라져 있다
    r = client.post(
        "/masterdata/items/new",
        data={"category": "I", "parent_id": str(box.id), "name": "시험 패드", "comp_qty": "3",
              "comp_packing": "separate", "plate_mode": "new",
              **_plate_data(db, _item(db, INSERT))},
        follow_redirects=False,
    )  # fmt: skip
    assert r.status_code in (302, 303), r.text[-400:]
    assert r.headers["location"].startswith(f"/masterdata/items/{box.id}?tab=components")
    comp = next(c for c in md.components(db, box.id) if c.child.name == "시험 패드")
    child = comp.child
    assert comp.qty == 3 and comp.packing == "separate" and child.customer_id == box.customer_id
    assert child.plate is not None and comp.supply == "make"
    # 혼자 앉은 작성 중 독판이면 품목 화면에서 공정을 고친다
    routing = ok(client, f"/masterdata/items/{child.id}?tab=routing")
    assert "보기만" not in routing
    # 개수가 없으면 양식 그대로
    r = client.post(
        "/masterdata/items/new",
        data={"category": "I", "parent_id": str(box.id), "name": "개수 없는 패드", "comp_qty": ""},
    )
    assert r.status_code == 422 and "개수" in r.text
    assert db.scalar(select(Item).where(Item.name == "개수 없는 패드")) is None


def test_input_process_choice(client: TestClient, db: Session) -> None:  # noqa: F811
    """제품 공정에 접착·조립이 둘 다 있으면 구성품을 넣을 공정을 고른다 (12/28)."""
    import pytest as _pytest

    from app.core.errors import BusinessError
    from tests.service.test_quote_items import _quote_item

    q = _quote(db)
    main = _quote_item(client, db, q, copy=BOX)
    line = next(ln for ln in q.lines if ln.item_id == main.id)
    assert [c for c, _ in md.input_process_choices(db, main)] == ["OP07", "OP10"]
    page = ok(client, f"/sales/quotes/{q.id}?step=2")
    assert 'name="process"' in page and "투입 공정" in page
    form = client.get(f"/sales/quotes/{q.id}/lines/{line.id}/components/new", headers=HX).text
    assert 'name="comp_process"' in form
    r = client.post(
        f"/sales/quotes/{q.id}/lines/{line.id}/components/new",
        data={"plate_id": str(line.layout_id), "name": "접착 패드", "comp_qty": "1",
              "comp_packing": "input", "comp_process": "OP07"},
        headers=HX,
    )  # fmt: skip
    assert r.status_code == 200, r.text[:300]
    comp = next(c for c in md.components(db, main.id) if c.child.name == "접착 패드")
    assert comp.input_process_code == "OP07"  # 마지막 공정(조립)이 아니라 고른 접착
    other = md.create_item(db, "A", {"name": "공정 밖 스티커", "sub_category": "ST"})
    with _pytest.raises(BusinessError, match="공정에 없는"), db.begin_nested():
        md.add_component(
            db, main, {"child_item_id": other.id, "qty": 1, "packing": "input",
                       "input_process_code": "OP09"},
        )  # fmt: skip
