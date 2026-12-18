"""부자재·부속품 직접 발주 (12/16): 공급사·품목·수량 → 작성 발주서 → 줄 더하기·빼기 → 입고."""

from collections.abc import Callable
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock
from app.core.auth.models import AppUser
from app.core.errors import BusinessError
from app.domain.masterdata.models import Item, MaterialPrice, Partner
from app.domain.material import manual
from app.domain.material.models import PurchaseOrder, StockLot
from tests.service.test_masterdata_web import client, login_as, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db


def _item(db: Session, code: str) -> Item:
    it = db.scalar(select(Item).where(Item.code == code))
    assert it is not None
    return it


def _supplier(db: Session, code: str = "V0004") -> Partner:
    p = db.scalar(select(Partner).where(Partner.code == code))
    assert p is not None
    return p


def test_create_manual_po_screen(client: TestClient, db: Session) -> None:  # noqa: F811
    plate, sticker, sup = _item(db, "RPL0001"), _item(db, "AST0001"), _supplier(db)
    db.add(
        MaterialPrice(item_id=plate.id, partner_id=sup.id, price_unit="PLATE", unit_price=D(9000))
    )
    db.flush()
    assert 'href="/purchase/subs/new"' in ok(client, "/purchase/orders")
    page = ok(client, "/purchase/orders/new")
    assert "CTP 판재 (RPL0001)" in page and "봉인 스티커 (AST0001)" in page
    assert "poSuggest(prices, partner, item)" in page and '"base"' in page
    assert "부자재" in page and "부속품" in page and "원지" not in page.split("<tbody>")[1]
    day = clock.today().isoformat()
    r = client.post(
        "/purchase/orders/new",
        data={
            "partner_id": sup.id,
            "note": "재고 보충",
            "item-1": plate.id,
            "qty-1": "50",
            "date-1": day,
            "item-2": sticker.id,
            "qty-2": "2000",
            "price-2": "12.5",
            "item-3": "",
            "qty-3": "",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text[:400]
    po = db.scalar(select(PurchaseOrder).where(PurchaseOrder.note == "재고 보충"))
    assert po is not None and po.status == "draft" and po.partner_id == sup.id
    a, b = po.lines
    assert (a.item_id, a.qty, a.unit_price, a.unit_code) == (plate.id, 50, 9000, "PLATE")
    assert (b.qty, b.unit_price, b.job_id) == (2000, D("12.5"), None)
    detail = ok(client, f"/purchase/orders/{po.id}")
    assert "부자재·부속품 더하기" in detail and "이 품목 빼기" in detail
    # 줄 더하기: 이 공급사 단가가 있는 품목이 먼저, 단가도 보인다
    adds = detail.split("부자재·부속품 더하기")[1]
    assert "공급사 단가 9,000원" in adds
    assert adds.index("CTP 판재") < adds.index("PS 판재")
    # 줄 더하기·빼기
    r = client.post(
        f"/purchase/orders/{po.id}/add-line",
        data={"item-1": plate.id, "qty-1": "10"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and len(po.lines) == 3 and po.lines[-1].seq == 30
    r = client.post(f"/purchase/orders/{po.id}/lines/{b.id}/delete", follow_redirects=False)
    assert r.status_code == 303 and [ln.item_id for ln in po.lines] == [plate.id, plate.id]
    # 발주 → 회신 대리 → 입고 = 일반 재고
    assert client.post(f"/purchase/orders/{po.id}/send", follow_redirects=False).status_code == 303
    assert po.status == "sent"
    assert client.post(f"/purchase/orders/{po.id}/lines/{a.id}/delete").status_code == 422


def test_manual_po_errors(client: TestClient, db: Session) -> None:  # noqa: F811
    sup = _supplier(db)
    r = client.post("/purchase/orders/new", data={"partner_id": sup.id})
    assert r.status_code == 422 and "한 줄 이상" in r.text
    r = client.post("/purchase/orders/new", data={"item-1": _item(db, "RPL0001").id, "qty-1": "5"})
    assert r.status_code == 422 and "공급사를 골라" in r.text and "selected" in r.text  # 입력 유지
    paper = db.scalar(select(Item).where(Item.category == "P"))
    assert paper is not None
    with pytest.raises(BusinessError, match="부자재·부속품만"):
        manual.create(db, sup.id, [manual.LineInput(paper.id, D(10))])
    with pytest.raises(BusinessError, match="0보다"):
        manual.create(db, sup.id, [manual.LineInput(_item(db, "AST0001").id, D(0))])


def test_received_manual_po_is_stock(client: TestClient, db: Session) -> None:  # noqa: F811
    from app.domain.material import service as mat

    sticker, sup = _item(db, "AST0001"), _supplier(db)
    po = manual.create(db, sup.id, [manual.LineInput(sticker.id, D(500), D(10))])
    mat.send_po(db, po)
    ln = po.lines[0]
    mat.accept(db, po, ln, [(D(500), clock.today())], mat.Actor(user_id=None, partner_id=sup.id))
    before = mat.available(db, sticker.id)
    mat.receive(db, ln.deliveries[0], D(500), None)
    lot = db.scalar(select(StockLot).where(StockLot.item_id == sticker.id))
    assert lot is not None and lot.customer_id is None  # 고객 전용 아닌 일반 재고
    assert mat.available(db, sticker.id) == before + 500


def test_only_purchasing_creates(client: TestClient, make_user: Callable[..., AppUser]) -> None:  # noqa: F811
    """부자재·부속품 발주서는 관리가 만든다 (12/18 역할 체계). 생산관리는 그 메뉴 없음."""
    planner = login_as(("planning",), make_user)
    assert planner.get("/purchase/orders/new").status_code == 403
    assert planner.get("/purchase/subs").status_code == 403
    buyer = login_as(("management",), make_user)
    assert "발주서 만들기" in ok(buyer, "/purchase/subs/new")


def test_price_table_supplier_first(client: TestClient, db: Session) -> None:  # noqa: F811
    plate, sup, other = _item(db, "RPL0001"), _supplier(db), _supplier(db, "V0005")
    db.add(
        MaterialPrice(item_id=plate.id, partner_id=sup.id, price_unit="PLATE", unit_price=D(9000))
    )
    db.add(
        MaterialPrice(item_id=plate.id, partner_id=other.id, price_unit="PLATE", unit_price=D(8000))
    )
    db.flush()
    by_partner, base = manual.price_table(db, [plate])
    assert by_partner[sup.id][plate.id] == 9000 and by_partner[other.id][plate.id] == 8000
    assert plate.id in base
    assert manual.default_price(db, plate, sup.id) == 9000  # 그 공급사 단가 먼저
    assert manual.default_price(db, plate, other.id) == 8000


def test_purchase_split_screens(client: TestClient, db: Session) -> None:  # noqa: F811
    """자재구매 구분 (12/16): 원지·원단 / 부자재·부속품 발주·입고, 부자재·부속품 재고·소요."""
    from app.domain.material import service as mat
    from app.domain.production.demo import seed_production_demo
    from app.domain.sales.demo import seed_sales_demo

    assert seed_sales_demo(db) and seed_production_demo(db)
    sheet_po = db.scalar(select(PurchaseOrder))
    assert sheet_po is not None
    sticker, sup = _item(db, "AST0001"), _supplier(db)
    sub_po = manual.create(db, sup.id, [manual.LineInput(sticker.id, D(300), D(10))])
    sheets, subs = ok(client, "/purchase/sheets"), ok(client, "/purchase/subs")
    assert sheet_po.code in ok(client, "/purchase/sheets?view=all")
    assert sub_po.code not in ok(client, "/purchase/sheets?view=all")
    assert sub_po.code in ok(client, "/purchase/subs?view=all")
    assert sheet_po.code not in ok(client, "/purchase/subs?view=all")
    assert "원지·원단 발주" in sheets and "부자재·부속품 발주" in subs
    # 3단 메뉴: 자재구매 › 원지·원단·부자재·부속품·전체 › 발주·입고(·재고·소요)
    assert 'href="/purchase/subs/receiving"' in subs and 'href="/purchase/subs/stock"' in subs
    detail = ok(client, f"/purchase/subs/{sub_po.id}")
    assert sub_po.code in detail and 'aria-current="page"' in detail
    # 발주 → 확약 → 구분 입고 화면
    mat.send_po(db, sub_po)
    ln = sub_po.lines[0]
    mat.accept(
        db, sub_po, ln, [(D(300), clock.today())], mat.Actor(user_id=None, partner_id=sup.id)
    )
    rec = ok(client, "/purchase/subs/receiving")
    assert sub_po.code in rec and f'href="/purchase/subs/{sub_po.id}"' in rec
    assert sub_po.code not in ok(client, "/purchase/sheets/receiving")
    d = ln.deliveries[0]
    r = client.post(
        f"/purchase/receiving/{d.id}",
        data={"qty": "300", "received_on": clock.today().isoformat()},
        headers={"referer": "http://testserver/purchase/subs/receiving"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"].startswith("/purchase/subs/receiving")
    # 재고·소요: 판재는 Job 소요가 있고 재고·발주가 없어 부족
    stock = ok(client, "/purchase/subs/stock")
    assert "봉인 스티커" in stock and "CTP 판재" in stock
    rows = {r.item.code: r for r in manual.stock_rows(db)}
    assert rows["AST0001"].on_hand >= 300
    plate = rows["RPL0001"]
    assert plate.unordered > 0 and plate.short == plate.unordered - max(plate.available, D(0))
    short = ok(client, "/purchase/subs/stock?short=true")
    assert "CTP 판재" in short and f"/purchase/subs/new?item={plate.item.id}&qty=" in short
    new = ok(client, f"/purchase/subs/new?item={plate.item.id}&qty=4")
    assert 'action="/purchase/subs/new"' in new and 'value="4"' in new


def _sent_sub_po(db: Session, qty: int = 100) -> PurchaseOrder:
    from app.domain.material import service as mat

    po = manual.create(
        db, _supplier(db).id, [manual.LineInput(_item(db, "AST0001").id, D(qty), D(10))]
    )
    mat.send_po(db, po)
    return po


def test_receive_sub_without_schedule(client: TestClient, db: Session) -> None:  # noqa: F811
    """부자재·부속품은 회신·납품 일정 없이도 들어온 만큼 입고 (12/16)."""
    from datetime import timedelta

    from app.domain.material import service as mat

    po = _sent_sub_po(db)
    ln = po.lines[0]
    assert ln.status == "ordered" and not ln.deliveries
    page = ok(client, "/purchase/subs/receiving")
    assert "일정 없이 입고" in page and f'action="/purchase/receiving/line/{ln.id}"' in page
    assert "일정 없이 입고" not in ok(client, "/purchase/sheets/receiving")
    r = client.post(
        f"/purchase/receiving/line/{ln.id}",
        data={"qty": "40", "received_on": clock.today().isoformat()},
        headers={"referer": "http://testserver/purchase/subs/receiving"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"].startswith("/purchase/subs/receiving")
    assert ln.status == "partial" and ln.deliveries[0].received_qty == 40
    assert manual.unscheduled_lines(db)[-1][2] == 60  # 남은 수량
    manual.receive_unscheduled(db, po, ln, D(60), None)
    assert ln.status == "done" and po.status == "closed"
    with pytest.raises(BusinessError, match="다 들어오기 전"):
        manual.receive_unscheduled(db, po, ln, D(1), None)
    # 확약된 일정이 있어도 먼저 들어오면 바로 받고, 다 받으면 남은 일정은 취소
    po2 = _sent_sub_po(db, 50)
    ln2 = po2.lines[0]
    later = clock.today() + timedelta(days=5)
    mat.accept(db, po2, ln2, [(D(50), later)], mat.Actor(user_id=None, partner_id=po2.partner_id))
    manual.receive_unscheduled(db, po2, ln2, D(50), None)
    assert ln2.status == "done"
    assert [d.status for d in ln2.deliveries] == ["cancelled", "received"]
    assert all(d.line_id != ln2.id for d in mat.expected_receipts(db))


def test_sheet_needs_schedule(client: TestClient, db: Session) -> None:  # noqa: F811
    from app.domain.production.demo import seed_production_demo
    from app.domain.sales.demo import seed_sales_demo

    assert seed_sales_demo(db) and seed_production_demo(db)
    po = db.scalar(select(PurchaseOrder))
    assert po is not None
    with pytest.raises(BusinessError, match="부자재·부속품만"):
        manual.receive_unscheduled(db, po, po.lines[0], D(1), None)


def test_group_roles(client: TestClient, db: Session, make_user: Callable[..., AppUser]) -> None:  # noqa: F811
    """원지·원단 = 영업 / 부자재·부속품 = 관리, 자기 구분만 (12/16, 12/18 역할 체계)."""
    from app.domain.production.demo import seed_production_demo
    from app.domain.sales.demo import seed_sales_demo

    assert seed_sales_demo(db) and seed_production_demo(db)
    sheet_po = db.scalar(select(PurchaseOrder))
    assert sheet_po is not None
    sub_po = _sent_sub_po(db)
    ln = sub_po.lines[0]
    subs = login_as(("management",), make_user)
    sheets = login_as(("sales",), make_user)
    # 메뉴: 자기 구분만, 전체 없음
    page = ok(subs, "/purchase/subs")
    assert 'href="/purchase/subs/stock"' in page and 'href="/purchase/sheets"' not in page
    assert 'href="/purchase/orders"' not in page and 'href="/purchase/subs/new"' in page
    assert subs.get("/purchase/sheets").status_code == 403
    assert subs.get("/purchase/orders").status_code == 403
    assert subs.get(f"/purchase/orders/{sheet_po.id}").status_code == 403
    assert subs.get(f"/purchase/subs/{sheet_po.id}").status_code == 403
    assert ok(subs, f"/purchase/subs/{sub_po.id}")
    assert "발주서 만들기" in ok(subs, "/purchase/subs/new")
    r = subs.post(f"/purchase/receiving/line/{ln.id}", data={"qty": "10"}, follow_redirects=False)
    assert r.status_code == 303 and ln.status == "partial"
    page = ok(sheets, "/purchase/sheets")
    assert 'href="/purchase/subs"' not in page and sheet_po.code in ok(
        sheets, "/purchase/sheets?view=all"
    )
    assert sheets.get("/purchase/subs/stock").status_code == 403
    assert sheets.get("/purchase/subs/new").status_code == 403
    assert sheets.post(f"/purchase/receiving/line/{ln.id}", data={"qty": "1"}).status_code == 403
    assert ok(sheets, f"/purchase/sheets/{sheet_po.id}")
    assert sheets.post(f"/purchase/orders/{sub_po.id}/cancel").status_code == 403
    # 원지·원단 발주서는 영업이 고친다
    sheet_ln = sheet_po.lines[0]
    if sheet_po.status == "draft":
        r = sheets.post(
            f"/purchase/orders/{sheet_po.id}/lines/{sheet_ln.id}",
            data={"qty": str(int(sheet_ln.qty)), "required_date": ""},
            follow_redirects=False,
        )
        assert r.status_code == 303


def test_department_roles(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    """부자재·부속품 = 관리, 원지·원단 입고 = 생산관리, 원지·원단 발주 = 영업 (12/16, 12/18)."""
    from app.domain.material import service as mat
    from app.domain.production.demo import seed_production_demo
    from app.domain.sales.demo import seed_sales_demo

    assert seed_sales_demo(db) and seed_production_demo(db)
    sheet_po = db.scalar(select(PurchaseOrder))
    assert sheet_po is not None and sheet_po.status == "sent"
    sub_po = _sent_sub_po(db)
    buyer = login_as(("management",), make_user)
    planner = login_as(("planning",), make_user)
    sales = login_as(("sales",), make_user)
    # 관리: 부자재·부속품만
    assert buyer.get("/purchase/sheets").status_code == 403
    assert buyer.get(f"/purchase/orders/{sheet_po.id}").status_code == 403
    assert sub_po.code in ok(buyer, "/purchase/subs?view=all")
    assert "발주서 만들기" in ok(buyer, "/purchase/subs/new")
    # 영업: 원지·원단 발주서 조회·처리, 부자재·부속품은 못 봄
    assert sheet_po.code in ok(sales, "/purchase/sheets?view=all")
    assert sales.get("/purchase/subs").status_code == 403
    assert sales.get("/purchase/sheets/receiving").status_code == 200
    # 원지·원단 입고 = 생산관리 (영업은 입고 버튼 없음)
    ln = sheet_po.lines[0]
    mat.accept(
        db,
        sheet_po,
        ln,
        [(ln.qty, clock.today())],
        mat.Actor(user_id=None, partner_id=sheet_po.partner_id),
    )
    d = ln.deliveries[0]
    assert f'action="/purchase/receiving/{d.id}"' not in ok(sales, "/purchase/sheets/receiving")
    assert sales.post(f"/purchase/receiving/{d.id}", data={"qty": "1"}).status_code == 403
    assert buyer.post(f"/purchase/receiving/{d.id}", data={"qty": "1"}).status_code == 403
    assert f'action="/purchase/receiving/{d.id}"' in ok(planner, "/purchase/sheets/receiving")
    r = planner.post(
        f"/purchase/receiving/{d.id}",
        data={"qty": str(int(d.qty)), "received_on": clock.today().isoformat()},
        follow_redirects=False,
    )
    assert r.status_code == 303 and d.status == "received"


def test_mrp_splits_sheet_and_sub_orders(client: TestClient, db: Session) -> None:  # noqa: F811
    """같은 공급사라도 원지·원단과 판재·부속품은 발주서를 나눈다 (발주 부서가 달라서)."""
    from app.domain.material import service as mat
    from app.domain.material.models import Requirement
    from app.domain.sales.demo import seed_sales_demo
    from app.domain.sales.models import SalesOrder

    assert seed_sales_demo(db)
    order = db.scalar(select(SalesOrder))
    assert order is not None
    plate, sup = _item(db, "RPL0001"), _supplier(db)  # V0004 = 원지 공급사
    paper = db.scalar(
        select(Item)
        .join(MaterialPrice, MaterialPrice.item_id == Item.id)
        .where(MaterialPrice.partner_id == sup.id, Item.category == "P")
    )
    assert paper is not None
    db.add(
        MaterialPrice(item_id=plate.id, partner_id=sup.id, price_unit="PLATE", unit_price=D(9000))
    )
    db.flush()
    reqs = []
    for it, kind in ((paper, "sheet"), (plate, "plate")):
        r = Requirement(
            order_id=order.id,
            item_id=it.id,
            kind=kind,
            gross_qty=D(10),
            allocated_qty=D(0),
            net_qty=D(10),
            unit_code=it.base_unit,
            action="purchase",
        )
        db.add(r)
        reqs.append(r)
    db.flush()
    pos = mat.draft_purchase_orders(db, reqs)
    assert len(pos) == 2 and all(po.partner_id == sup.id for po in pos)
    assert sorted({ln.item.category for ln in po.lines}.pop() for po in pos) == ["P", "R"]
