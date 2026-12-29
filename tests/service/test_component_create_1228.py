"""구성품 만들기 (12/28): 완제품에 구성품을 넣을 때 새 제작 구성품(패드·속지)도 바로 만든다.

- 같은 판: 제품의 판에 조 수만큼 앉는다 (판 정보·판 공정은 그 판 것, 원가는 판 배부 몫)
- 새 판: 넣은 판 정보로 독판, 판 공정은 사양으로, 만드는 원가는 구성비에 더한다
- 품목 구성품 탭. 혼자 앉은 작성 중 독판 구성품은 품목 화면에서 공정을 고친다
"""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item
from app.web.erp.masters.engine import display_value
from app.web.erp.masters.specs import PLATE_GROUP_FIELDS, item_fields
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처
from tests.service.test_quote_inline import BOX, _item

pytestmark = pytest.mark.db
INSERT = "I001050005100"  # 데모 패드 (판 정보를 빌려 쓴다)


def _plate_data(db: Session, src: Item) -> dict[str, Any]:
    return {
        f.name: display_value(db, f, getattr(src, f.name, None))
        for f in item_fields("I")
        if f.name in PLATE_GROUP_FIELDS
    }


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

    main = _item(db, BOX)
    assert [c for c, _ in md.input_process_choices(db, main)] == ["OP07", "OP10"]
    pad = md.create_item(db, "A", {"name": "접착 패드", "sub_category": "ST"})
    comp = md.add_component(
        db, main, {"child_item_id": pad.id, "qty": 1, "packing": "input",
                   "input_process_code": "OP07"},
    )  # fmt: skip
    assert comp.input_process_code == "OP07"  # 마지막 공정(조립)이 아니라 고른 접착
    other = md.create_item(db, "A", {"name": "공정 밖 스티커", "sub_category": "ST"})
    with _pytest.raises(BusinessError, match="공정에 없는"), db.begin_nested():
        md.add_component(
            db, main, {"child_item_id": other.id, "qty": 1, "packing": "input",
                       "input_process_code": "OP09"},
        )  # fmt: skip
