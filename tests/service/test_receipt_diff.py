"""입고 수량 차이 처리 (12/22): 차이 표시 → 종료 · 추가 요청(확약·출하·입고) · 반려."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock
from app.core.auth.models import AppUser
from app.core.db import get_db
from app.core.errors import BusinessError
from app.domain.masterdata.models import Partner
from app.domain.material import manual, receipt_diff
from app.domain.material import service as mat
from app.domain.material.models import Delivery, PurchaseOrder, PurchaseOrderLine, StockLot
from app.web.portal.main import app as portal_app
from tests.service.test_auth import csrf_of, login
from tests.service.test_manual_po import _item, _sent_sub_po
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db
ME = mat.Actor(user_id=None)


def _confirmed(db: Session, po: PurchaseOrder) -> tuple[PurchaseOrderLine, Delivery]:
    ln = po.lines[0]
    mat.accept(db, po, ln, [(ln.qty, clock.today())], mat.Actor(None, partner_id=po.partner_id))
    return ln, ln.deliveries[0]


def test_short_receipt_shows_diff_then_close(client: TestClient, db: Session) -> None:  # noqa: F811
    po = _sent_sub_po(db)
    ln, d = _confirmed(db, po)
    page = ok(client, "/purchase/subs/receiving")
    assert "발주 일정보다" in page  # 입고 폼의 차이 표시 (수량을 바꾸면 보임)
    r = client.post(f"/purchase/receiving/{d.id}", data={"qty": "80"},
                    headers={"referer": "http://testserver/purchase/subs/receiving"},
                    follow_redirects=False)  # fmt: skip
    assert r.status_code == 303 and "msg=received_diff" in r.headers["location"]
    assert d.diff_action == "open" and ln.status == "partial"
    page = ok(client, "/purchase/subs/receiving")
    assert "입고 수량 차이 처리" in page and "덜 들어옴" in page
    assert f'action="/purchase/deliveries/{d.id}/diff"' in page
    assert "입고 수량 차이 처리" in ok(client, f"/purchase/subs/{po.id}")

    r = client.post(f"/purchase/deliveries/{d.id}/diff", data={"action": "close", "note": "끝"},
                    headers={"referer": "http://testserver/purchase/subs/receiving"},
                    follow_redirects=False)  # fmt: skip
    assert r.status_code == 303 and "msg=receipt_closed" in r.headers["location"]
    assert d.diff_action == "closed" and ln.status == "done" and po.status == "closed"
    assert receipt_diff.open_diffs(db, po_id=po.id) == []
    assert "차이 종료" in ok(client, f"/purchase/subs/{po.id}")
    with pytest.raises(BusinessError):  # 이미 처리
        receipt_diff.close(db, po, ln, d, ME)


def test_request_more_confirm_ship_receive(client: TestClient, db: Session) -> None:  # noqa: F811
    po = _sent_sub_po(db)
    ln, d = _confirmed(db, po)
    mat.receive(db, d, D(70), None)
    new = receipt_diff.request_more(db, po, ln, d, ME, want=clock.today())
    assert new.qty == D(30) and new.status == "requested" and new.request_of_id == d.id
    assert d.diff_action == "more" and ln.status == "partial"
    assert new not in mat.expected_receipts(db)  # 확약 전에는 입고 예정 아님
    with pytest.raises(BusinessError):  # 확약 전에는 출하 통지 불가
        mat.ship_notice(db, po, ln, new, ME, shipped_on=clock.today(), qty=new.qty)

    them = mat.Actor(None, partner_id=po.partner_id, method="portal")
    receipt_diff.confirm_requested(db, po, ln, new, clock.today(), them)
    assert new.status == "confirmed" and new in mat.expected_receipts(db)
    mat.ship_notice(db, po, ln, new, them, shipped_on=clock.today(), qty=new.qty)
    mat.receive(db, new, D(30), None)
    assert new.diff_action is None and ln.status == "done" and po.status == "closed"
    kinds = [r.kind for r in ln.replies]
    assert "more" in kinds and "confirm_more" in kinds


def test_over_delivery_cannot_request_more(client: TestClient, db: Session) -> None:  # noqa: F811
    po = _sent_sub_po(db)
    ln, d = _confirmed(db, po)
    mat.receive(db, d, D(110), None)
    assert d.diff_action == "open" and ln.status == "done"  # 더 들어와도 차이는 표시
    with pytest.raises(BusinessError, match="추가 요청"):
        receipt_diff.request_more(db, po, ln, d, ME)
    receipt_diff.close(db, po, ln, d, ME)
    assert d.diff_action == "closed"


def test_return_rejects_whole_receipt(client: TestClient, db: Session) -> None:  # noqa: F811
    po = _sent_sub_po(db)
    ln, d = _confirmed(db, po)
    mat.receive(db, d, D(90), None)
    db.flush()
    assert db.scalar(select(StockLot).where(StockLot.delivery_id == d.id)) is not None
    with pytest.raises(BusinessError, match="사유"):
        receipt_diff.return_delivery(db, po, ln, d, ME, "")
    new = receipt_diff.return_delivery(db, po, ln, d, ME, "인쇄 불량")
    db.flush()
    assert db.scalar(select(StockLot).where(StockLot.delivery_id == d.id)) is None
    assert d.status == "returned" and d.diff_action == "returned"
    assert new.qty == D(100) and new.status == "requested"  # 일정 수량 그대로 다시 요청
    assert mat.received_total(ln) == 0 and ln.status == "confirmed" and po.status == "sent"
    assert manual.open_qty(ln) == D(100)


def test_return_blocked_when_lot_used(client: TestClient, db: Session) -> None:  # noqa: F811
    po = _sent_sub_po(db)
    ln, d = _confirmed(db, po)
    mat.receive(db, d, D(90), None)
    db.flush()
    lot = db.scalar(select(StockLot).where(StockLot.delivery_id == d.id))
    assert lot is not None
    lot.qty = D(50)  # 일부 썼다
    with pytest.raises(BusinessError, match="반려할 수 없어요"):
        receipt_diff.return_delivery(db, po, ln, d, ME, "불량")


def _override(db: Session) -> Callable[[], Iterator[Session]]:
    def override() -> Iterator[Session]:
        sp = db.begin_nested()
        try:
            yield db
            if sp.is_active:
                sp.commit()
        except Exception:
            if sp.is_active:
                sp.rollback()
            raise

    return override


def test_portal_confirms_requested_delivery(
    make_user: Callable[..., AppUser],
    client: TestClient,  # noqa: F811
    db: Session,
) -> None:
    user = make_user(roles=("partner_work",), partner=True)
    assert user.partner_id
    c = TestClient(portal_app)
    login(c, user)
    c.headers["X-CSRF-Token"] = csrf_of(c.get("/").text)
    sup = db.get(Partner, user.partner_id)
    assert sup is not None
    sup.kind = "both"  # 테스트 협력사를 공급사로도
    po = manual.create(
        db, user.partner_id, [manual.LineInput(_item(db, "AST0001").id, D(100), D(10))]
    )
    mat.send_po(db, po)
    ln, d = _confirmed(db, po)
    mat.receive(db, d, D(60), None)
    new = receipt_diff.request_more(db, po, ln, d, ME, want=clock.today())
    db.flush()
    portal_app.dependency_overrides[get_db] = _override(db)
    try:
        assert "확약 요청" in c.get("/po").text
        page = c.get(f"/po/{po.id}").text
        assert f"/deliveries/{new.id}/confirm" in page and "덜 들어와 추가 요청" in page
        r = c.post(f"/po/{po.id}/lines/{ln.id}/deliveries/{new.id}/confirm",
                   data={"on": clock.today().isoformat()}, follow_redirects=False)  # fmt: skip
        assert r.status_code == 303
        assert new.status == "confirmed"
        assert f"/deliveries/{new.id}/ship" in c.get(f"/po/{po.id}").text
    finally:
        portal_app.dependency_overrides.pop(get_db, None)


# ======================================== 12/23 입고 상태: 반려·전량 거부·불합격


def test_return_after_full_receipt(client: TestClient, db: Session) -> None:  # noqa: F811
    """수량대로 들어왔어도 품질 문제면 쓰기 전에 반려한다."""
    po = _sent_sub_po(db)
    ln, d = _confirmed(db, po)
    mat.receive(db, d, D(100), None)
    db.flush()
    assert d.diff_action is None and ln.status == "done" and receipt_diff.returnable(db, d)
    page = ok(client, "/purchase/subs/receiving")
    assert "반려 사유 (필수" in page
    r = client.post(f"/purchase/deliveries/{d.id}/diff",
                    data={"action": "return", "reason": "인쇄 번짐"},
                    headers={"referer": "http://testserver/purchase/subs/receiving"},
                    follow_redirects=False)  # fmt: skip
    assert r.status_code == 303 and "msg=receipt_returned" in r.headers["location"]
    assert d.status == "returned" and mat.received_total(ln) == 0
    assert ln.status == "confirmed" and po.status == "sent"
    assert not receipt_diff.returnable(db, d)


def test_refuse_whole_delivery(client: TestClient, db: Session) -> None:  # noqa: F811
    """전량 거부: 입고하지 않고 돌려보냄, Lot 없이 같은 수량을 다시 요청."""
    po = _sent_sub_po(db)
    ln, d = _confirmed(db, po)
    page = ok(client, "/purchase/subs/receiving")
    assert "전량 거부" in page
    with pytest.raises(BusinessError, match="사유"):
        receipt_diff.refuse(db, po, ln, d, ME, " ")
    r = client.post(f"/purchase/deliveries/{d.id}/diff",
                    data={"action": "refuse", "reason": "젖은 채로 옴"},
                    headers={"referer": "http://testserver/purchase/subs/receiving"},
                    follow_redirects=False)  # fmt: skip
    assert r.status_code == 303 and "msg=receipt_refused" in r.headers["location"]
    db.flush()
    assert d.status == "returned" and d.diff_note == "젖은 채로 옴"
    assert db.scalar(select(StockLot).where(StockLot.delivery_id == d.id)) is None
    new = next(x for x in ln.deliveries if x.request_of_id == d.id)
    assert new.qty == d.qty and new.status == "requested"
    assert d not in mat.expected_receipts(db) and ln.status == "confirmed"
    assert any("전량 거부" in rp.summary for rp in ln.replies)
    with pytest.raises(BusinessError, match="입고 예정인"):
        receipt_diff.refuse(db, po, ln, d, ME, "또")


def test_inspection_reject_any_item(client: TestClient, db: Session) -> None:  # noqa: F811
    """입고 검사 불합격은 구성품만이 아니라 모든 품목 (원지·원단 포함)."""
    po = _sent_sub_po(db)
    _, d = _confirmed(db, po)
    assert 'name="reject_qty"' in ok(client, "/purchase/subs/receiving")
    lot = mat.receive(db, d, D(100), None, reject_qty=D(15), reject_reason="찢어짐")
    assert lot.qty == 85 and d.reject_qty == 15 and d.diff_action == "open"


def test_menus_sheets_in_production_pallets_in_shipping() -> None:
    """12/23: 원지·원단(발주·입고·재고)은 생산관리, 파렛트 재고는 출하."""
    from app.web.erp.nav import NAV

    groups = {g.label: g for s in NAV for g in s.groups}
    sheets = [i for i in groups["생산관리"].items if i.part == "원지·원단"]
    assert [i.href for i in sheets] == [
        "/purchase/sheets",
        "/purchase/sheets/receiving",
        "/purchase/sheets/stock",
    ]
    assert not any(i.href.startswith("/purchase/sheets") for i in groups["자재구매"].items)
    assert any(i.href == "/production/pallets" for i in groups["출하"].items)
    assert not any(i.href == "/production/pallets" for i in groups["생산관리"].items)


def test_sheet_stock_screen(client: TestClient, db: Session) -> None:  # noqa: F811
    from app.domain.masterdata.models import Item

    paper = db.scalar(select(Item).where(Item.category == "P").limit(1))
    assert paper is not None
    for no, qty, cust in (("T-SH-1", 500, False), ("T-SH-2", 200, True)):
        db.add(StockLot(lot_no=no, item_id=paper.id, qty=D(qty), sheet_length=1000,
                        sheet_width=700, received_on=clock.today(),
                        customer_id=None))  # fmt: skip
        if cust:  # 고객 전용 표시는 customer_id
            from app.domain.masterdata.models import Customer

            c = db.scalar(select(Customer).limit(1))
            db.flush()
            lot = db.scalar(select(StockLot).where(StockLot.lot_no == no))
            assert lot is not None and c is not None
            lot.customer_id = c.id
    db.flush()
    row = next(r for r in mat.sheet_stock(db, paper.code) if r.size.text == "1000×700")
    assert (row.on_hand, row.customer, row.at_partner) == (700, 200, 0)
    page = ok(client, f"/purchase/sheets/stock?q={paper.code}")
    assert "원지·원단 재고" in page and "1000×700" in page and "T-SH-2" in page
