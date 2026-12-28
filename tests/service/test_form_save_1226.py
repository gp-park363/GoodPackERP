"""12/26: 구성품은 별도 포장 / 공정 투입만, 머리(탭까지) 고정, 줄 표는 아래 [저장]으로 한 번에."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item, ProductComponent
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db


def _box_with_insert(db: Session) -> tuple[Item, ProductComponent]:
    comp = db.scalar(select(ProductComponent).order_by(ProductComponent.id).limit(1))
    assert comp is not None
    parent = db.get(Item, comp.parent_item_id)
    assert parent is not None
    return parent, comp


def test_component_only_packing(client: TestClient, db: Session) -> None:  # noqa: F811
    parent, comp = _box_with_insert(db)
    page = ok(client, f"/masterdata/items/{parent.id}?tab=components")
    assert 'name="supply"' not in page
    # 제품 공정에 접착·조립이 둘 다 있으면 투입 공정을 고른다 (12/28)
    assert ('name="input_process_code"' in page) == (len(md.input_process_choices(db, parent)) > 1)
    assert (
        'name="packing"' in page and "data-batch-row" in page and 'hx-trigger="change"' not in page
    )
    form = page.split("구성품 넣기</h3>")[1].split("</form>")[0]
    assert (
        {"child_item_id", "qty", "packing"}
        <= {n.split('"')[0] for n in form.split('name="')[1:]}
        <= {"child_item_id", "qty", "packing", "input_process_code"}
    )
    # 별도 포장 → 공정 투입: 투입 공정은 제품의 마지막 공정
    r = client.post(
        f"/masterdata/items/{parent.id}/components/{comp.id}",
        data={"qty": "2", "packing": "separate"},
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200 and comp.packing == "separate" and comp.input_process_code is None
    client.post(
        f"/masterdata/items/{parent.id}/components/{comp.id}",
        data={"qty": "2", "packing": "input"},
        headers={"HX-Request": "true"},
    )
    last = md.routing_lines(db, parent.id)[-1].process_code
    assert comp.packing == "input" and comp.input_process_code == last and comp.qty == 2

    # 구성품 품목: 박스 정보는 장·폭·고만, 구성품 탭 없음, 공정은 판을 따라 보기만
    child = db.get(Item, comp.child_item_id)
    assert child is not None and child.category == "I"
    basic = ok(client, f"/masterdata/items/{child.id}")
    assert ">박스 규격</h3>" in basic and ">포장단위</h3>" not in basic
    assert ">싸바리 보드</h3>" not in basic and "?tab=components" not in basic
    routing = ok(client, f"/masterdata/items/{child.id}?tab=routing")
    assert "생산 공정은 판을 따라요" in routing and "data-batch-row" not in routing


def test_head_with_tabs_is_one_block(client: TestClient, db: Session) -> None:  # noqa: F811
    parent, _comp = _box_with_insert(db)
    page = ok(client, f"/masterdata/items/{parent.id}")
    head = page.split('<header class="v2-head">')[1].split("</header>")[0]
    assert 'class="v2-pagehead"' in head and "?tab=routing" in head  # 상세 탭이 머리 안에
    assert page.count('<p class="page-desc">') == 1
    codes = ok(client, "/masterdata/codes")
    assert "data-batch-row" in codes and 'hx-trigger="change"' not in codes
