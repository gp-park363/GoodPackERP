"""견적품 (12/15, 변경 검토 3.9): 코드 없이 견적, 수주 1차 확정 때 코드·품목 확정, 견적 판 구성."""

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core.errors import BusinessError
from app.domain.masterdata import service as md
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Customer, Item
from app.domain.sales import service as sales
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Quote, SalesOrder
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
    assert "새 판 (새 제품)" in page and "기존 제품 사양 바꾸기" in page
    it = _quote_item(client, db, q)
    assert it.status == "quote" and it.code == f"{q.code}-1" and it.serial is None
    assert it.revision_of_id is None and md.routing_lines(db, it.id)  # 사양으로 기본 공정
    assert q.lines[-1].tiers  # 넣고 바로 계산
    # 기준정보 품목 목록에는 안 보이고, 영업 › 견적품에서 본다 (12/15)
    assert it.code not in ok(client, "/masterdata/items?category=F")
    assert it.code not in ok(client, "/masterdata/items?category=F&status=quote")
    page = ok(client, "/sales/quote-items")
    assert it.code in page and it.name in page and q.code in page and "새 제품" in page
    assert 'href="/sales/quote-items"' in page  # 영업 메뉴
    assert it.code not in ok(client, "/sales/quote-items?q=없는이름")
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
    sales.transition_quote(db, q, "lost", lost_kind="price")
    assert it.is_active is False and db.get(Item, it.id) is not None  # 지우지 않는다
    sales.transition_quote(db, q, "reopen")
    assert it.is_active is True


def _order_from_quote(db: Session, q: Quote) -> SalesOrder:
    db.refresh(q)
    return sales.quote_to_order(db, q, {ln.id: ln.tiers[0].id for ln in q.lines})


def test_order_confirm_codes_quote_items(client: TestClient, db: Session) -> None:  # noqa: F811
    """수주 1차 확정 (3.9 R4): 새 제품 → 새 코드, 사양 변경(바꾼 것 없음) → 원래 품목 그대로,
    사양 변경(바꿈) → 원래 품목 리비전. 품목은 확정, 디자인 번호도 정식 코드로."""
    assert seed_sales_demo(db)
    box = _box(db)
    q = _new_quote(db)
    new = _quote_item(client, db, q)
    same = _quote_item(client, db, q, copy=BOX)
    changed = _quote_item(client, db, q, copy=BOX)
    changed.length = (changed.length or Decimal(100)) + 5
    design = sales.create_design(db, {"item_id": new.id})
    assert design.code.startswith(f"{q.code}-1-")  # 견적 단계 시안: 임시 코드
    temp_new = new.code
    o = _order_from_quote(db, q)
    page = ok(client, f"/sales/orders/{o.id}")
    assert "견적품 코드" in page and f'name="code-{new.id}"' in page
    assert f'value="same:{box.id}" selected' in page  # 바꾼 게 없으면 그대로가 기본
    assert f'value="rev:{box.id}" selected' in page  # 바꾸면 리비전이 기본
    r = client.post(f"/sales/orders/{o.id}/confirm", data={}, follow_redirects=False)
    assert r.status_code == 303
    db.refresh(o)
    assert o.status == "confirmed"
    db.refresh(new)
    assert new.status == "confirmed" and new.code != temp_new and new.serial is not None
    assert new.code.startswith("F") and new.revision == 0
    db.refresh(design)
    assert design.code.startswith(new.code + "-")
    db.refresh(changed)
    assert changed.status == "confirmed" and changed.serial == box.serial
    assert changed.revision > box.revision and changed.revision_of_id == box.id
    db.refresh(same)
    assert same.status == "quote" and same.is_active is False  # 이력으로 남는다
    items = {ln.item_id for ln in o.lines if ln.parent_line_id is None}
    assert items == {new.id, box.id, changed.id}
    assert box.status == "confirmed"  # 품목 확정 = 수주 1차 확정


def test_order_confirm_choice_new_code_for_spec_change(
    client: TestClient,  # noqa: F811
    db: Session,
) -> None:
    assert seed_sales_demo(db)
    q = _new_quote(db)
    it = _quote_item(client, db, q, copy=BOX)
    o = _order_from_quote(db, q)
    sales.confirm_order(db, o, {it.id: "new"})
    assert it.status == "confirmed" and it.revision == 0 and it.revision_of_id is None
    assert it.code != _box(db).code


def test_quote_layout_designation(client: TestClient, db: Session) -> None:  # noqa: F811
    """② 판 카드 (3.9 R2, 12/15 단계, 12/25 판 대장 3단계): 견적품마다 견적 판(독판)이 생기고,
    [판 옮기기]로 다른 견적 판에 앉히면 합판, 조·부속품은 판 카드에서. 새 독판으로 빼면 판 사양을
    이어받은 견적 판, 안 쓰는 견적 판은 중지. 목형실이 확정하면 정식 판 코드."""
    assert seed_sales_demo(db)
    q = _new_quote(db)
    main = _quote_item(client, db, q, copy=BOX)
    acc = _quote_item(client, db, q, copy=BOX)
    acc.name = "부속 트레이"
    db.flush()
    db.refresh(q)
    lm, la = (next(ln for ln in q.lines if ln.item_id == i.id) for i in (main, acc))
    lay, solo = lm.layout, la.layout
    assert lay is not None and solo is not None and lay.id != solo.id
    assert lay.code == f"{q.code}-L1" and solo.code == f"{q.code}-L2"
    page = ok(client, f"/sales/quotes/{q.id}?step=2")
    assert "② 판·제품" in page and "저장하고 계산" in page and 'name="grp-' not in page
    assert f'name="move-{la.id}"' in page and "제품 앉히기" in page
    hx = {"HX-Request": "true", "HX-Target": "quote-body"}
    # 부속품을 본체의 판으로 옮기면 합판, 부속품의 독판은 중지
    r = client.post(
        f"/sales/quotes/{q.id}/lines/{la.id}/move", data={f"move-{la.id}": lay.id}, headers=hx
    )
    assert r.status_code == 200, r.text[:300]
    db.refresh(la)
    assert la.layout_id == lay.id and solo.status == "stopped"
    assert main.base_layout_id == acc.base_layout_id == lay.id
    grid = {
        f"up-{lm.id}": "4",
        f"acc-shown-{lm.id}": "1",
        f"tiers-{lm.id}": "1,000 / 3,000",
        f"up-{la.id}": "2",
        f"acc-shown-{la.id}": "1",
        f"acc-{la.id}": "on",
        f"tiers-{la.id}": "1,000 / 3,000",
    }
    r = client.post(f"/sales/quotes/{q.id}/compose", data=grid, headers=hx)
    assert r.status_code == 200, r.text[:300]
    assert "공정비 산출 근거" in r.text or "산출 단가" in r.text  # ③ 계산으로 넘어감
    db.refresh(lm)
    db.refresh(la)
    assert lm.layout_id == la.layout_id == lay.id and lay.layout_type == "mixed"
    assert lm.up == 4 and lm.allocation_ratio == 1  # 부속품 몫까지 본체로
    assert la.allocation_ratio == 0
    assert [t.qty for t in lm.tiers] == [1000, 3000]
    acc_line = next(ll for ll in lay.lines if ll.item_id == acc.id)
    assert acc_line.is_accessory and acc_line.allocation_ratio == 0 and acc_line.up == 2
    # 그대로 다시 보내면 판을 새로 만들지 않는다
    r = client.post(f"/sales/quotes/{q.id}/compose", data=grid, headers=hx)
    assert r.status_code == 200 and [x.id for x in sales.quote_layouts(db, q)] == [lay.id]
    # 부속품만 남으면 안 된다
    with pytest.raises(BusinessError, match="부속품만"), db.begin_nested():
        sales.move_quote_line(db, q, lm, None)
    db.refresh(q)
    lm, la = (next(ln for ln in q.lines if ln.item_id == i.id) for i in (main, acc))
    # 부속품을 새 독판으로: 판 사양을 이어받은 견적 판, 조 그대로, 혼자라 본체(원지 몫 전부)
    r = client.post(
        f"/sales/quotes/{q.id}/lines/{la.id}/move", data={f"move-{la.id}": "new"}, headers=hx
    )
    assert r.status_code == 200, r.text[:300]
    db.refresh(la)
    db.refresh(lay)
    new_solo = la.layout
    assert new_solo is not None and new_solo.code == f"{q.code}-L3" and la.up == 2
    assert la.allocation_ratio == 1 and not new_solo.lines[0].is_accessory
    assert acc.base_layout_id == new_solo.id and new_solo.sheet_item_id == lay.sheet_item_id
    assert [ll.item_id for ll in lay.lines] == [main.id] and lay.layout_type == "single"
    assert [x.id for x in sales.quote_layouts(db, q)] == [lay.id, new_solo.id]
    # 목형실 확정 → 정식 코드
    md.confirm_layout(db, lay)
    assert not lay.code_pending and lay.code.startswith("L") and lay.status == "confirmed"


def test_quote_item_customer_locked(client: TestClient, db: Session) -> None:  # noqa: F811
    """견적품 고객은 견적 고객으로 잠근다 (다른 값이 와도), 복사도 견적 고객 제품만."""
    assert seed_sales_demo(db)
    box = _box(db)
    other = Customer(code="09999", name="다른 고객")
    db.add(other)
    db.flush()
    md.create_item(db, "F", {"customer_id": other.id, "name": "다른 고객 박스"})
    other_box = db.scalar(select(Item).where(Item.name == "다른 고객 박스"))
    assert other_box is not None
    q = _new_quote(db)
    page = ok(client, f"/masterdata/items/new?category=F&quote={q.id}")
    data = _form_data(page, "/masterdata/items/new")
    assert "customer_id" not in data  # 잠긴 칸 (보기만)
    assert box.code in page and other_box.code not in page  # 복사 목록은 견적 고객 제품만
    src = _form_data(
        ok(client, f"/masterdata/items/new?category=F&copy={BOX}"), "/masterdata/items/new"
    )
    src.pop("copy_from", None)
    data = {**src, **data, "name": "견적 새 박스", "customer_id": other.code}
    r = client.post("/masterdata/items/new", data=data, follow_redirects=False)
    assert r.status_code == 303
    db.refresh(q)
    assert q.lines[-1].item.customer_id == q.customer_id
    r = client.get(f"/masterdata/items/new?category=F&quote={q.id}&copy={other_box.code}")
    assert r.status_code == 422 and "견적 고객" in r.text + r.headers.get("HX-Trigger", "")
