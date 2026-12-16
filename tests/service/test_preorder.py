"""v1.4 7단계: 원지·원단 선발주, 수주 확정 때 맞춰 보기, 남는 수량 처리, 고객 전용 재고 (3.10)."""

from collections.abc import Callable
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core import clock, setting
from app.core.auth.models import AppUser
from app.core.db import get_db
from app.core.errors import BusinessError
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Item, MaterialPrice
from app.domain.material import preorder
from app.domain.material import service as mat
from app.domain.material.models import PurchaseOrder, Requirement, StockLot
from app.domain.production.models import Job
from app.domain.sales import release
from app.domain.sales import service as sales
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Design, SalesOrder
from app.web.erp.main import app as erp_app
from tests.service.test_auth import csrf_of, login
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db

PAPER, BOARD = "PMNL35007881091", "SEFK0107881091"


@pytest.fixture
def demo(db: Session) -> Session:
    """등록 상태 수주 (합판 구성 확정: 원지 + 합지 원단, 견적 산출 1,011매)."""
    assert seed_demo(db)
    assert seed_sales_demo(db)
    return db


def _order(db: Session) -> SalesOrder:
    o = db.scalar(select(SalesOrder))
    assert o is not None and o.status == "draft"
    return o


def _item(db: Session, code: str) -> Item:
    it = db.scalar(select(Item).where(Item.code == code))
    assert it is not None
    return it


def _confirm(db: Session, o: SalesOrder) -> Job:
    d = db.scalar(select(Design).where(Design.code == "I001050005100-D01-00"))
    assert d is not None
    sales.reply_proof(db, d, "confirmed", replied_by="김담당")
    release.confirm_and_release(db, o)  # 1차 확정 → 납기 → 생산 확정 (맞춰 보기)
    job = db.scalar(select(Job).where(Job.order_id == o.id))
    assert job is not None
    return job


def _receive(db: Session, req: Requirement) -> StockLot:
    line = preorder.po_line_of(db, req)
    assert line is not None
    po = db.get(PurchaseOrder, line.po_id)
    assert po is not None
    if po.status == "draft":
        mat.send_po(db, po)
    mat.accept(db, po, line, [(line.qty, clock.today())], mat.Actor(user_id=None))
    return mat.receive(db, line.deliveries[0], line.qty, None)


def _sheet_reqs(db: Session, job: Job, code: str) -> list[Requirement]:
    return [
        r
        for r in db.scalars(
            select(Requirement).where(Requirement.job_id == job.id, Requirement.kind == "sheet")
        )
        if r.item.code == code
    ]


def test_suggest_and_create(demo: Session) -> None:
    o = _order(demo)
    sug = {s.item.code: s for s in preorder.suggest(demo, o)}
    assert set(sug) == {PAPER, BOARD}
    assert sug[PAPER].qty == 1011 and sug[PAPER].source == "합판 구성 확정값"
    req = preorder.create(demo, o, sug[PAPER].item.id, D(1100))
    line = preorder.po_line_of(demo, req)
    assert req.preorder and req.job_id is None and req.order_id == o.id
    assert line is not None and line.preorder_order_id == o.id and line.job_id is None
    assert line.note is not None and line.note.startswith(preorder.NOTE) and line.qty == 1100
    with pytest.raises(BusinessError, match="원지·원단"):
        preorder.create(demo, o, _item(demo, "RPL0001").id, D(10))
    preorder.cancel(demo, req)  # 발주 초안이면 취소된다
    assert preorder.preorders(demo, o.id) == []


def test_receive_becomes_customer_stock(demo: Session) -> None:
    o = _order(demo)
    paper = _item(demo, PAPER)
    req = preorder.create(demo, o, paper.id, D(1100))
    lot = _receive(demo, req)
    assert lot.customer_id == o.customer_id
    assert mat.customer_stock(demo, o.customer_id) == [(paper, D(1100))]
    # 다른 고객은 이 재고를 쓸 수 없다
    assert mat.available(demo, paper.id, o.customer_id) == 1100
    assert mat.available(demo, paper.id, o.customer_id + 999) == 0


def test_match_more_than_needed_leaves_customer_stock(demo: Session) -> None:
    o = _order(demo)
    paper = _item(demo, PAPER)
    req = preorder.create(demo, o, paper.id, D(1500))
    job = _confirm(demo, o)
    assert req.matched_at is not None and req.job_id == job.id
    assert preorder.po_line_of(demo, req).job_id == job.id  # type: ignore[union-attr]
    assert req.gross_qty == job.input_sheets
    assert req.leftover_qty == 1500 - job.input_sheets and req.leftover_option == "stock"
    # 원지는 선발주로 채워서 새 소요 없음, 합지 원단은 MRP가 따로 잡는다
    assert _sheet_reqs(demo, job, PAPER) == [req]
    assert len(_sheet_reqs(demo, job, BOARD)) == 1
    _receive(demo, req)
    assert req.written_off_qty == 0  # 고객 재고로 남긴다


def test_match_short_adds_requirement(demo: Session) -> None:
    o = _order(demo)
    req = preorder.create(demo, o, _item(demo, PAPER).id, D(500))
    job = _confirm(demo, o)
    extra = [r for r in _sheet_reqs(demo, job, PAPER) if r is not req]
    assert len(extra) == 1 and extra[0].gross_qty == job.input_sheets - 500
    assert extra[0].po_line_id is not None  # 추가 발주 초안


def test_mismatch_draft_is_dropped(demo: Session) -> None:
    o = _order(demo)
    paper = _item(demo, PAPER)
    other = Item(
        code="PART30007881091",
        name="아트 300g 788×1091",
        category="P",
        base_unit=paper.base_unit,
        sheet_length=paper.sheet_length,
        sheet_width=paper.sheet_width,
    )
    demo.add(other)
    demo.flush()
    price = demo.scalar(select(MaterialPrice).where(MaterialPrice.item_id == paper.id))
    assert price is not None
    demo.add(
        MaterialPrice(
            item_id=other.id,
            partner_id=price.partner_id,
            price_unit=price.price_unit,
            unit_price=price.unit_price,
        )
    )
    demo.flush()
    preorder.create(demo, o, other.id, D(1000))
    job = _confirm(demo, o)
    assert preorder.preorders(demo, o.id) == []  # 자재가 달라 발주 초안째 지웠다
    assert len(_sheet_reqs(demo, job, PAPER)) == 1  # MRP가 맞는 원지로


def test_leftover_loss_writes_off(demo: Session) -> None:
    setting.set_value(demo, setting.PREORDER_LEFTOVER, "loss")
    o = _order(demo)
    req = preorder.create(demo, o, _item(demo, PAPER).id, D(1500))
    job = _confirm(demo, o)
    left = D(1500) - job.input_sheets
    assert req.leftover_option == "loss" and req.written_off_qty == 0  # 아직 안 들어옴
    lot = _receive(demo, req)
    assert req.written_off_qty == left and lot.qty == job.input_sheets
    assert req.loss_amount > 0 and req.loss_on == clock.today()
    assert preorder.losses(demo, clock.today().strftime("%Y-%m")) == [req]
    with pytest.raises(BusinessError, match="이미 손실"):
        preorder.decide_leftover(demo, req, "stock")


def test_leftover_decision_after_receipt(demo: Session) -> None:
    o = _order(demo)
    req = preorder.create(demo, o, _item(demo, PAPER).id, D(1500))
    lot = _receive(demo, req)
    job = _confirm(demo, o)
    preorder.decide_leftover(demo, req, "loss")  # 건별로 바꾼다 → 바로 뺀다
    assert lot.qty == job.input_sheets and req.written_off_qty == D(1500) - job.input_sheets


def test_cancel_and_create_guards(demo: Session) -> None:
    o = _order(demo)
    req = preorder.create(demo, o, _item(demo, PAPER).id, D(800))
    line = preorder.po_line_of(demo, req)
    assert line is not None
    po = demo.get(PurchaseOrder, line.po_id)
    assert po is not None
    mat.send_po(demo, po)
    with pytest.raises(BusinessError, match="이미 보낸 발주"):
        preorder.cancel(demo, req)
    _confirm(demo, o)
    with pytest.raises(BusinessError, match="생산 확정 전"):
        preorder.create(demo, o, _item(demo, PAPER).id, D(10))


def test_web_preorder_tab(client: TestClient, db: Session) -> None:  # noqa: F811
    assert seed_sales_demo(db)
    o = _order(db)
    page = ok(client, f"/sales/orders/{o.id}?tab=preorder")
    assert "확정하고 선발주" in page and "기준 단가" in page and PAPER in page
    r = client.post(
        f"/sales/orders/{o.id}/preorders",
        data={"item_id": PAPER, "qty": "1011"},
        headers={"HX-Request": "true", "HX-Target": "tab"},
    )
    assert r.status_code == 200 and "합판 미확정" in r.text
    (req,) = preorder.preorders(db, o.id)
    _receive(db, req)
    assert "사용 가능한 재고" in ok(client, f"/sales/orders/{o.id}")


def test_web_leftover_needs_cost_decide(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    """개정안 3.13: 선발주 = 영업, 남는 수량 처리 결정 = 영업 팀장급·재무."""
    assert seed_sales_demo(db)
    o = _order(db)
    req = preorder.create(db, o, _item(db, PAPER).id, D(1500))
    _confirm(db, o)
    assert req.leftover_qty > 0
    url = f"/sales/orders/{o.id}/preorders/{req.id}/leftover"

    def as_user(roles: tuple[str, ...]) -> None:
        client.cookies.clear()
        client.headers.pop("X-CSRF-Token", None)
        override = erp_app.dependency_overrides.pop(get_db)  # 로그인은 커밋된 사용자로
        try:
            login(client, make_user(roles=roles))
            client.headers["X-CSRF-Token"] = csrf_of(client.get("/").text)
        finally:
            erp_app.dependency_overrides[get_db] = override

    as_user(("sales",))
    assert url not in ok(client, f"/sales/orders/{o.id}?tab=preorder")
    r = client.post(url, data={"option": "loss"}, headers={"HX-Request": "true"})
    assert r.status_code == 403 and req.leftover_option == "stock"

    as_user(("sales", "sales_lead"))
    assert url in ok(client, f"/sales/orders/{o.id}?tab=preorder")
    r = client.post(url, data={"option": "loss"}, headers={"HX-Request": "true"})
    assert r.status_code == 200 and req.leftover_option == "loss"


def test_preorder_price_from_quote(demo: Session) -> None:
    """공급사 단가가 없어도 견적 산출 시트 단가로 선발주한다 (12/16). 영업이 공급사·단가 확정."""
    from app.domain.masterdata.models import Partner, SheetPrice
    from app.domain.sales.models import QuoteLine

    o = _order(demo)
    paper = _item(demo, PAPER)
    for p in demo.scalars(select(MaterialPrice).where(MaterialPrice.item_id == paper.id)):
        p.is_active = False
    from sqlalchemy import delete

    demo.execute(delete(SheetPrice))  # 표준 단가도 없다 (테스트 트랜잭션 안)
    assert mat.supplier_price(demo, paper) is None
    # 견적이 없으면 기준 단가가 없다 → 공급사·단가를 넣어야 한다
    quote_id, o.quote_id = o.quote_id, None
    assert preorder.price_bases(demo, o, paper) == []
    with pytest.raises(BusinessError, match="공급사를 골라"):
        preorder.create(demo, o, paper.id, D(100))
    # 견적 산출 단가가 기준
    if quote_id is None:
        quote_id = sales.create_quote(demo, {"customer_id": o.customer_id}).id
    ql = demo.scalar(select(QuoteLine).where(QuoteLine.quote_id == quote_id))
    if ql is None or ql.sheet_item_id != paper.id:
        pytest.skip("데모 견적에 원지 줄이 없어요")
    ql.sheet_price = D("123.4567")
    o.quote_id = quote_id
    demo.flush()
    (b,) = preorder.price_bases(demo, o, paper)
    assert (b.source, b.price, b.partner) == ("견적 산출", D("123.4567"), None)
    supplier = demo.scalar(select(Partner).where(Partner.kind.in_(("supply", "both"))))
    assert supplier is not None
    with pytest.raises(BusinessError, match="공급사를 골라"):  # 견적은 공급사를 모른다
        preorder.create(demo, o, paper.id, D(100))
    req = preorder.create(demo, o, paper.id, D(100), partner_id=supplier.id)
    line = preorder.po_line_of(demo, req)
    assert line is not None and line.unit_price == D("123.4567")
    assert line.note is not None and "단가 견적 산출" in line.note
    po = demo.get(PurchaseOrder, line.po_id)
    assert po is not None and po.partner_id == supplier.id
    # 영업이 단가를 바꿔 확정
    req2 = preorder.create(demo, o, paper.id, D(50), partner_id=supplier.id, unit_price=D(130))
    line2 = preorder.po_line_of(demo, req2)
    assert line2 is not None and line2.unit_price == 130 and "영업 확정" in (line2.note or "")
