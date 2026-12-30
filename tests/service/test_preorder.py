"""v1.4 7단계: 원지·원단 선발주, 고객 발주 확정 때 맞춰 보기,
남는 수량 처리, 고객 전용 재고 (3.10)."""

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
from app.domain.masterdata import service as md
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Item
from app.domain.masterdata.sheet_size import SheetSize
from app.domain.material import preorder
from app.domain.material import service as mat
from app.domain.material.models import PurchaseOrder, PurchaseOrderLine, Requirement, StockLot
from app.domain.production.models import Job
from app.domain.sales import release
from app.domain.sales import service as sales
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Design, Quote, SalesOrder
from app.web.erp.main import app as erp_app
from tests.service.test_auth import csrf_of, login
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db

PAPER, BOARD = "PMNL350", "SK01E0"
SIZE = SheetSize(788, 1091)


@pytest.fixture
def demo(db: Session) -> Session:
    """등록 상태 고객 발주 (판 구성 확정: 원지 + 합지 원단, 견적 산출 1,011매)."""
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
    assert sug[PAPER].qty == 1011 and sug[PAPER].source == "판 구성 확정값"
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
    assert mat.customer_stock(demo, o.customer_id) == [(paper, SIZE, D(1100))]
    # 다른 고객은 이 재고를 쓸 수 없다
    assert mat.available(demo, paper.id, o.customer_id, SIZE) == 1100
    assert mat.available(demo, paper.id, o.customer_id + 999, SIZE) == 0
    # 규격이 다르면 다른 재고: 장·폭이 뒤바뀌어도, 더 작아도 쓰지 않는다 (12/20)
    assert mat.available(demo, paper.id, o.customer_id, SheetSize(1091, 788)) == 0
    assert mat.available(demo, paper.id, o.customer_id, SheetSize(545, 788)) == 0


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
        code="PART300",
        name="아트 300g",
        category="P",
        paper_type="ART",
        gsm=300,
        base_unit=paper.base_unit,
    )
    demo.add(other)
    demo.flush()
    opt = md.sheet_price_options(demo, paper, SIZE)[0]
    demo.add(md.sheet_price_for(other, opt.partner.id, SIZE, opt.per_sheet))
    demo.flush()
    with pytest.raises(BusinessError, match="규격"):  # 제안에 없는 자재는 규격을 넣어야 한다
        preorder.create(demo, o, other.id, D(1000))
    preorder.create(demo, o, other.id, D(1000), size=SIZE)
    preorder.create(demo, o, paper.id, D(1000), size=SheetSize(800, 1100))  # 규격이 다름
    job = _confirm(demo, o)
    assert preorder.preorders(demo, o.id) == []  # 자재·규격이 달라 발주 초안째 지웠다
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
    assert r.status_code == 200 and "판 구성 미확정" in r.text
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
    from sqlalchemy import delete

    demo.execute(delete(SheetPrice))  # 표준 단가도 없다 (테스트 트랜잭션 안)
    assert mat.supplier_price(demo, paper, size=SIZE) is None
    # 견적이 없으면 기준 단가가 없다 → 공급사·단가를 넣어야 한다
    quote_id, o.quote_id = o.quote_id, None
    assert preorder.price_bases(demo, o, paper, SIZE) == []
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
    (b,) = preorder.price_bases(demo, o, paper, SIZE)
    assert preorder.price_bases(demo, o, paper, SheetSize(545, 788)) == []  # 다른 규격 매당 단가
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


def test_stock_price_and_po_follow_size(demo: Session) -> None:
    """원지 코드는 같아도 규격마다 다른 재고 (12/20): 충당·발주·입고·재고 조회가 규격을 나눈다."""
    from app.domain.shipping import service as shipping

    o = _order(demo)
    paper = _item(demo, PAPER)
    small = SheetSize(545, 788)
    lot = StockLot(
        lot_no="T-SMALL", item_id=paper.id, qty=D(5000), sheet_length=545, sheet_width=788
    )
    demo.add(lot)
    demo.flush()
    job = _confirm(demo, o)
    (req,) = _sheet_reqs(demo, job, PAPER)
    assert req.size == SIZE == job.layout.size
    assert req.allocated_qty == 0 and req.net_qty == job.input_sheets
    line = demo.get(PurchaseOrderLine, req.po_line_id)
    assert line is not None and line.size == SIZE and line.unit_price == 180
    po = demo.get(PurchaseOrder, line.po_id)
    assert po is not None
    mat.send_po(demo, po)
    mat.accept(demo, po, line, [(line.qty, clock.today())], mat.Actor(user_id=None))
    got = mat.receive(demo, line.deliveries[0], line.qty, None, maker=" 한솔 ")
    assert got.size == SIZE and got.maker == "한솔"
    assert mat.on_hand(demo, paper.id, small) == 5000
    assert mat.on_hand(demo, paper.id, SIZE) == line.qty
    rows = {r.lots[0].size: r.qty for r in shipping.stock(demo, "P") if r.item is paper}
    assert rows == {SIZE: line.qty, small: D(5000)}


def test_sheet_receipt_needs_size(demo: Session) -> None:
    o = _order(demo)
    req = preorder.create(demo, o, _item(demo, PAPER).id, D(100))
    line = preorder.po_line_of(demo, req)
    assert line is not None
    line.sheet_length = line.sheet_width = None
    with pytest.raises(BusinessError, match="규격"):
        _receive(demo, req)


def test_liner_size_differs_from_paper(demo: Session) -> None:
    """합지 원단 규격이 원지와 다르면 견적·제안·소요·발주·입고가 각자 규격으로 간다 (12/20)."""
    o = _order(demo)
    paper, board = _item(demo, PAPER), _item(demo, BOARD)
    big = SheetSize(800, 1100)
    (ln,) = {ln.layout_id: ln for ln in o.lines if ln.layout_id}.values()
    lay = ln.layout
    assert lay is not None
    for target in (lay, *(ll.item for ll in lay.lines)):
        target.liner_length, target.liner_width = big
    demo.flush()
    assert lay.sheets == [(paper.id, SIZE), (board.id, big)]
    assert lay.sizes_text == "원지 788×1091 · 원단 800×1100"
    # 견적: 원단 단가는 원단 규격으로 (788×1091 260원보다 비싸다)
    q = demo.get(Quote, o.quote_id)
    assert q is not None
    line = next(x for x in q.lines if x.liner_item_id == board.id)
    assert any("원단 788×1091 → 800×1100" in r for r in sales.stale_reasons(line))
    derived = sales._derived(demo, line.item, lay, "CTP")
    opts = md.sheet_price_options(demo, board, big)
    assert derived["liner_price"] == opts[0].per_sheet > 260 and derived["sheet_price"] == 180
    assert (derived["liner_length"], derived["liner_width"]) == big
    # 선발주 제안도 자재마다 자기 규격
    assert {s.item.code: s.size for s in preorder.suggest(demo, o)} == {PAPER: SIZE, BOARD: big}
    pre = preorder.create(demo, o, board.id, D(500))
    assert pre.size == big
    # 원지 규격의 원단 재고는 충당하지 않는다
    demo.add(
        StockLot(
            lot_no="T-LINER", item_id=board.id, qty=D(9000), sheet_length=788, sheet_width=1091
        )
    )
    demo.flush()
    job = _confirm(demo, o)
    assert pre.matched_at is not None and pre.job_id == job.id
    (paper_req,) = _sheet_reqs(demo, job, PAPER)
    assert paper_req.size == SIZE and paper_req.net_qty == job.input_sheets
    (more,) = [r for r in _sheet_reqs(demo, job, BOARD) if r is not pre]
    assert more.size == big and more.allocated_qty == 0
    assert more.net_qty == job.input_sheets - 500
    po_line = preorder.po_line_of(demo, more)
    assert po_line is not None and po_line.size == big
    assert po_line.unit_price == opts[0].per_sheet.quantize(D("0.0001"))
    assert _receive(demo, more).size == big


def test_release_po_follows_quote_supplier(demo: Session) -> None:
    """생산 확정 발주 초안도 견적에서 적용한 공급사·단가를 따른다 (12/21, 변경 검토 7.11).
    견적 단가와 같은 공급사가 없으면 싼 표준 단가."""
    from app.domain.masterdata.models import Partner, SheetPrice
    from app.domain.sales.models import QuoteLine

    o = _order(demo)
    paper = _item(demo, PAPER)
    ql = demo.scalar(
        select(QuoteLine).where(
            QuoteLine.quote_id == o.quote_id, QuoteLine.sheet_item_id == paper.id
        )
    )
    assert ql is not None and ql.size == SIZE
    cheap = md.sheet_price_options(demo, paper, SIZE)[0]
    other = demo.scalar(
        select(Partner).where(Partner.kind.in_(("supply", "both")), Partner.id != cheap.partner.id)
    )
    assert other is not None
    demo.add(  # 더 비싼 공급사 표준 단가 → 영업이 견적에서 이 공급사를 적용
        SheetPrice(
            partner_id=other.id,
            category="P",
            paper_type=paper.paper_type,
            gsm=paper.gsm,
            sheet_length=SIZE.length,
            sheet_width=SIZE.width,
            price_unit="SHT",
            unit_price=cheap.per_sheet + 20,
        )
    )
    demo.flush()
    ql.sheet_price = cheap.per_sheet + 20
    demo.flush()
    job = _confirm(demo, o)
    (req,) = _sheet_reqs(demo, job, PAPER)
    line = demo.get(PurchaseOrderLine, req.po_line_id)
    assert line is not None and line.unit_price == cheap.per_sheet + 20
    po = demo.get(PurchaseOrder, line.po_id)
    assert po is not None and po.partner_id == other.id


def test_cancel_order_settles_preorders(demo: Session) -> None:
    """고객 발주 취소 (12/23): 초안 선발주는 지우고, 보낸 선발주는 전부 남는 수량 → 선발주 탭."""
    from app.domain.costing import service as costing

    o = _order(demo)
    sent = preorder.create(demo, o, _item(demo, PAPER).id, D(1500))
    lot = _receive(demo, sent)  # 보내고 들어옴 = 고객 재고
    draft = preorder.create(demo, o, _item(demo, PAPER).id, D(300))
    impact = sales.cancel_impact(demo, o)
    assert any("발주 초안을 지워요" in x for x in impact)
    assert any("남는 수량(고객 재고)" in x for x in impact)

    msgs = sales.cancel_order(demo, o, "고객 취소")
    assert any("초안을 지웠어요" in m for m in msgs) and any("남는 수량" in m for m in msgs)
    assert preorder.preorders(demo, o.id) == [sent]
    assert draft not in demo  # 초안 발주 줄과 함께 지움
    assert sent.matched_at is not None and sent.leftover_qty == D(1500)
    assert sent.leftover_option == "stock" and lot.qty == D(1500)  # 기본: 고객 재고로 둔다
    pend = costing.order_cancel_losses(demo, o).pending
    assert any("고객 재고로 둠" in p.note for p in pend)

    preorder.decide_leftover(demo, sent, "loss")  # 쓸 일이 없으면 손실로
    assert lot.qty == 0 and sent.written_off_qty == D(1500) and sent.loss_amount > 0
    got = costing.order_cancel_losses(demo, o)
    assert [r.kind for r in got.rows] == ["preorder"] and got.total == sent.loss_amount
    assert not any("고객 재고로 둠" in p.note for p in got.pending)


def test_settle_preorder_of_order_cancelled_before(
    client: TestClient,  # noqa: F811
    db: Session,
) -> None:
    """12/23 전에 취소한 고객 발주: 선발주 탭 [취소 정리]."""
    assert seed_sales_demo(db)
    o = _order(db)
    req = preorder.create(db, o, _item(db, PAPER).id, D(800))
    line = preorder.po_line_of(db, req)
    assert line is not None
    po = db.get(PurchaseOrder, line.po_id)
    assert po is not None
    mat.send_po(db, po)
    o.status = "cancelled"  # 훅 없이 취소된 옛 고객 발주
    db.flush()
    page = ok(client, f"/sales/orders/{o.id}?tab=preorder")
    assert f"/preorders/{req.id}/settle" in page
    r = client.post(
        f"/sales/orders/{o.id}/preorders/{req.id}/settle",
        headers={"HX-Request": "true", "HX-Target": "tab"},
    )
    assert r.status_code == 200 and "남는 수량" in r.text
    assert req.matched_at is not None and req.leftover_qty == D(800)
    with pytest.raises(BusinessError, match="이미 정리"):
        preorder.settle_cancelled(db, req)
