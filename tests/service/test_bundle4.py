"""완제품 기준정보 변경 4번 묶음 (변경 검토 3.4~3.8)."""

import json
from collections.abc import Callable, Iterator
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

import app.core.models
from app.core import clock
from app.core.auth.models import AppUser
from app.core.auth.service import create_user
from app.core.context import Actor, acting_as
from app.core.db import get_db
from app.core.errors import BusinessError
from app.core.notify import Notification
from app.domain.masterdata import service as md
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import CustomerAddress, Item, Layout, Partner, RoutingLine
from app.domain.material import preorder
from app.domain.sales import prep, review, sheet_change
from app.domain.sales import service as sales
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import QuoteLine, SalesOrder, SalesOrderLine
from app.web.erp.main import app
from tests.service.test_auth import csrf_of, login

pytestmark = pytest.mark.db

BOX, INSERT = "F001050002300", "I001050005100"


@pytest.fixture
def demo(db: Session) -> Session:
    assert seed_demo(db)
    assert seed_sales_demo(db)
    return db


@pytest.fixture
def as_role(make_user: Callable[..., AppUser], db: Session) -> Iterator[Callable[..., TestClient]]:
    """역할을 준 사용자로 로그인한 화면 (요청은 테스트 세션의 savepoint 안에서)."""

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

    def make(*roles: str) -> TestClient:
        c = TestClient(app)
        app.dependency_overrides.pop(get_db, None)
        login(c, make_user(roles=roles))
        c.headers["X-CSRF-Token"] = csrf_of(c.get("/").text)
        app.dependency_overrides[get_db] = override
        return c

    yield make
    app.dependency_overrides.pop(get_db, None)


def _item(db: Session, code: str) -> Item:
    it = db.scalar(select(Item).where(Item.code == code))
    assert it is not None
    return it


def _outsourcable_line(db: Session, item: Item) -> RoutingLine:
    ln = next(
        ln
        for ln in md.routing_lines(db, item.id)  # 판 공정 + 제품 공정 (12/24)
        if ln.process.outsourcable and ln.process.inhouse_capable
    )
    return ln


def _outsourcer(db: Session) -> Partner:
    p = db.scalar(select(Partner).where(Partner.kind.in_(("outsource", "both"))))
    assert p is not None
    return p


# ---------------------------------------------------------------- 3.4 제품 공정 정보


def test_production_adjusts_routing_and_sales_is_told(demo: Session) -> None:
    """생산의 공정 조정 → 영업 승인 (12/18): 요청 때 개당 원가 전후, 승인 때 반영."""
    from app.domain.production import changes

    rep = create_user(demo, "rt-sales", "영업", "test-password-1", roles=("sales",))
    box = _item(demo, BOX)
    ln = _outsourcable_line(demo, box)
    was_out = ln.is_outsourced
    partner = _outsourcer(demo)
    values = {"is_outsourced": not was_out, "partner_id": partner.id if not was_out else None}
    cr = changes.request_routing_adjust(demo, ln, values, "외주처 일정", item=box)
    assert cr is not None and ln.is_outsourced is was_out  # 승인 전에는 그대로
    assert "→" in cr.summary and changes.side_of(cr) == "sales"
    note = demo.scalar(
        select(Notification).where(
            Notification.kind == "production.change_request",
            Notification.recipient_user_id == rep.id,
        )
    )
    assert note is not None and box.code in note.title and note.link == f"/board/change/{cr.id}"
    changes.approve(demo, cr)
    assert ln.is_outsourced is (not was_out)
    with pytest.raises(BusinessError, match="사내/외주·외주처·세부 공정·순서만"):
        changes.request_routing_adjust(demo, ln, {"loss_rate": 0})
    assert changes.request_routing_adjust(demo, ln, {"seq": ln.seq}) is None  # 바뀐 것 없음


def test_routing_screen_by_role(
    make_user: Callable[..., AppUser], demo: Session, as_role: Callable[..., TestClient]
) -> None:
    """make_user를 먼저 받아야 테스트 세션이 먼저 되돌려진 뒤 사용자를 지운다."""
    box = _item(demo, BOX)
    ln = _outsourcable_line(demo, box)
    planner = as_role("planning")
    page = planner.get(f"/masterdata/items/{box.id}?tab=routing").text
    assert "영업 승인 요청" in page and "이 공정을 뺄까요?" not in page
    assert planner.post(f"/masterdata/items/{box.id}/routing/{ln.id}/delete").status_code == 403
    old = ln.seq
    r = planner.post(f"/masterdata/items/{box.id}/routing/{ln.id}", data={"seq": str(old + 1)})
    demo.refresh(ln)
    # 순서는 생산이 바꿀 수 있지만 영업 승인 뒤 (12/18)
    assert r.status_code == 200 and ln.seq == old
    assert "공정 조정" in planner.get(f"/masterdata/items/{box.id}?tab=routing").text
    seller = as_role("sales")
    assert "이 공정을 뺄까요?" in seller.get(f"/masterdata/items/{box.id}?tab=routing").text
    page = seller.get("/sales/changes").text  # 게시판 변경 요청 글로 (12/25)
    assert "공정 조정" in page
    from app.domain.production import changes

    (cr,) = changes.pending(demo, side="sales")
    assert 'value="approve"' in seller.get(f"/board/change/{cr.id}").text
    assert planner.post(f"/sales/changes/{cr.id}/approve").status_code == 403
    # 자신의 건만 (12/18): 품목을 등록한 영업이 있으면 그 사람만 승인
    other = create_user(demo, "rt-other", "다른 영업", "test-password-1", roles=("sales",))
    owner = create_user(demo, "rt-owner", "등록 영업", "test-password-1", roles=("sales",))
    assert changes.deciders(demo, cr) == sorted(
        u for u in changes.users_with_permission(demo, "masterdata.routing.edit", explicit=True)
    )  # 등록자(데모)가 영업이 아니면 영업 누구나
    box.created_by = owner.id
    demo.flush()
    assert changes.deciders(demo, cr) == [owner.id]
    assert not changes.may_decide(demo, cr, other.id, frozenset({"masterdata.routing.edit"}))
    r = seller.post(f"/sales/changes/{cr.id}/approve")
    assert r.status_code >= 400 and "다른 담당자" in r.text
    assert "등록 영업" in seller.get(f"/board/change/{cr.id}").text  # 승인할 사람
    box.created_by = None
    demo.flush()
    r = seller.post(f"/sales/changes/{cr.id}/approve", follow_redirects=False)
    demo.refresh(ln)
    assert r.status_code == 303 and ln.seq == old + 1 and cr.status == "approved"


def test_routing_grid_edit(
    make_user: Callable[..., AppUser], demo: Session, as_role: Callable[..., TestClient]
) -> None:
    """공정 탭 그리드에서 바로 고치기 (12/15): 작업처 칸 하나로 자체/외주, 순번·로스율도."""
    box = _item(demo, BOX)
    ln = _outsourcable_line(demo, box)
    partner = _outsourcer(demo)
    seller = as_role("sales")
    url = f"/masterdata/items/{box.id}/routing/{ln.id}"
    page = seller.get(f"/masterdata/items/{box.id}?tab=routing").text
    # 바꾼 줄은 아래 [저장]으로 한 번에 (12/26): 줄마다 보낼 주소
    assert f'data-batch-row="{url}"' in page and 'name="grid"' in page and "공정 추가" in page
    form = {
        "grid": "1",
        "seq": str(ln.seq + 1),
        "process_detail_id": ln.detail.code if ln.detail else "",
        "partner_id": partner.code,
        "loss_rate": "3",
        "lead_time_days": "2",
        "note": "첫 줄\n둘째 줄",
    }
    r = seller.post(url, data=form, headers={"HX-Request": "true"})
    demo.refresh(ln)
    toast = json.loads(r.headers["HX-Trigger"])["toast"]["message"]
    assert r.status_code == 200 and toast == "공정 줄을 고쳤어요"
    assert ln.is_outsourced and ln.partner_id == partner.id
    assert str(ln.seq) == form["seq"] and float(ln.loss_rate or 0) == 0.03
    assert ln.note is None and 'name="note"' not in page
    r = seller.post(url, data={**form, "partner_id": ""}, headers={"HX-Request": "true"})
    demo.refresh(ln)
    assert r.status_code == 200 and not ln.is_outsourced and ln.partner_id is None
    # 공정 추가도 같은 한 줄 (작업처 = 외주처)
    add = {
        "grid": "1",
        "seq": "995",
        "process_code": ln.process_code,
        "process_detail_id": form["process_detail_id"],
        "partner_id": partner.code,
        "loss_rate": "",
        "lead_time_days": "",
    }
    r = seller.post(f"/masterdata/items/{box.id}/routing", data=add, headers={"HX-Request": "true"})
    assert r.status_code == 200, r.text[:300]
    new = demo.scalar(
        select(RoutingLine).where(
            (RoutingLine.item_id == box.id) | (RoutingLine.layout_id == box.base_layout_id),
            RoutingLine.seq == 995,
        )
    )
    assert new is not None and new.is_outsourced and new.partner_id == partner.id
    assert new.note is None


# ---------------------------------------------------------------- 3.5 디자인 검토


def _order_line(db: Session) -> SalesOrderLine:
    ln = db.scalar(select(SalesOrderLine).where(SalesOrderLine.demand_kind == "order").limit(1))
    assert ln is not None
    return ln


def test_design_review_request_answer_and_tags(demo: Session) -> None:
    designer = create_user(demo, "rv-design", "디자인", "test-password-1", roles=("design",))
    rep = create_user(demo, "rv-sales", "영업", "test-password-1", roles=("sales",))
    ol = _order_line(demo)
    with acting_as(Actor(user_id=rep.id, label="rv-sales")):
        rv = review.request(demo, order_line=ol, text="별색 2도 되는지", reply_by=None)
    assert rv.quote_line_id is not None  # 견적에서 온 라인이면 견적 라인도 이어 둔다
    assert review.tag(review.latest(demo, order_line=ol)) == "review"
    assert demo.scalar(
        select(Notification).where(
            Notification.kind == "design.review", Notification.recipient_user_id == designer.id
        )
    )
    with pytest.raises(BusinessError, match="이미 검토 중"):
        review.request(demo, order_line=ol, text="다시")
    with pytest.raises(BusinessError, match="의견"):
        review.answer(demo, rv, "no", None)
    review.answer(demo, rv, "conditional", "별색 1도로 줄이면 가능")
    assert review.tag(rv) == "review_cond" and rv.status == "answered"
    assert demo.scalar(
        select(Notification).where(
            Notification.kind == "design.review_answered", Notification.recipient_user_id == rep.id
        )
    )
    # 견적 라인에서도 같은 검토가 보인다 (견적 → 고객 발주로 이어짐)
    ql = demo.get(QuoteLine, rv.quote_line_id)
    assert ql is not None and review.latest(demo, quote_line=ql) is rv
    assert review.carry_to_order in sales.QUOTE_LINE_CONVERTED_HOOKS
    # 검토 중이어도 1차 확정은 막지 않는다
    o = demo.get(SalesOrder, ol.order_id)
    assert o is not None
    review.request(demo, order_line=ol, text="다시 확인")
    sales.confirm_order(demo, o)
    assert o.status == "confirmed"


def test_design_review_screens(
    make_user: Callable[..., AppUser], demo: Session, as_role: Callable[..., TestClient]
) -> None:
    ol = _order_line(demo)
    seller = as_role("sales")
    r = seller.post(
        "/sales/design-reviews/request",
        data={"order_line": str(ol.id), "text": "박 후가공 되는지"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "디자인 검토 중" in seller.get(f"/sales/orders/{ol.order_id}").text
    rv = review.latest(demo, order_line=ol)
    assert rv is not None
    assert (
        seller.post(f"/sales/design-reviews/{rv.id}/answer", data={"result": "ok"}).status_code
        == 403
    )
    designer = as_role("design")
    # 12/17 디자인 검토는 디자인 의뢰 화면에 합쳤다 (예전 주소는 그리로)
    old = designer.get("/sales/design-reviews", follow_redirects=False)
    assert old.status_code == 303 and old.headers["location"] == "/sales/requests#reviews"
    page = designer.get("/sales/requests").text
    assert 'id="reviews"' in page and "박 후가공 되는지" in page and "회신</button>" in page
    r = designer.post(
        f"/sales/design-reviews/{rv.id}/answer", data={"result": "ok"}, follow_redirects=False
    )
    assert r.status_code == 303 and rv.result == "ok"
    assert r.headers["location"].startswith("/sales/requests")

    # 견적에서는 디자인 검토를 따로 요청하지 않는다: 디자인 의뢰에서 함께 본다 (12/15)
    ql = demo.scalars(select(QuoteLine)).first()
    assert ql is not None
    with pytest.raises(BusinessError, match="따로 요청하지 않아요"):
        review.request(demo, quote_line=ql, text="별색 되는지")
    r = seller.post("/sales/design-reviews/request", data={"quote_line": str(ql.id), "text": "x"})
    assert r.status_code == 422
    page = seller.get(f"/sales/quotes/{ql.quote_id}").text
    assert "디자인 검토 요청" not in page and 'action="/sales/design-reviews/request"' not in page


# ---------------------------------------------------------------- 3.6 발주 변경·비용


PAPER = "PMNL350"


def _draft_layout_with_preorder(db: Session) -> tuple[SalesOrder, Layout]:
    """등록 고객 발주의 박스·속지를 새 버전(작성) 판 구성에 놓고 원지를 선발주한 상태."""
    o = db.scalar(select(SalesOrder))
    assert o is not None
    lay = db.scalar(select(Layout).where(Layout.code == "L00105001201"))
    assert lay is not None
    new = md.new_layout_version(db, lay)
    for ln in o.lines:
        ln.layout_id = new.id
    db.flush()
    preorder.create(db, o, _item(db, PAPER).id, D(1100))
    return o, new


def test_sheet_change_blocks_confirm_until_sales_resolves(demo: Session) -> None:
    o, lay = _draft_layout_with_preorder(demo)
    (p,) = sheet_change.purchases(demo, lay)
    assert p.order is o and p.item.code == PAPER and "발주서를 고쳐요" in p.hint
    ch = sheet_change.propose(demo, lay, "시트 788×1091 → 820×1100")
    with pytest.raises(BusinessError, match="이미 발주 변경"):
        sheet_change.propose(demo, lay, "다시")
    with pytest.raises(BusinessError, match="발주 변경 처리 중"):
        md.confirm_layout(demo, lay)
    with pytest.raises(BusinessError, match="처리 내용"):
        sheet_change.resolve(demo, ch, "")
    sheet_change.resolve(
        demo,
        ch,
        "발주서 규격 변경",
        [
            sheet_change.CostInput(o.id, "charge", D(50000), "고객 규격 변경"),
            sheet_change.CostInput(o.id, "loss", D(12000), "재재단"),
        ],
    )
    assert ch.status == "done"
    md.confirm_layout(demo, lay)  # 처리 끝나면 확정
    costs = sheet_change.costs_of_order(demo, o.id)
    assert [(c.kind, c.amount) for c in costs] == [("charge", 50000), ("loss", 12000)]
    sums, rows = sheet_change.month_costs(demo, clock.today())
    assert sums["charge"] == 50000 and sums["loss"] == 12000 and len(rows) == 2
    with pytest.raises(BusinessError, match="0보다"):
        sheet_change.add_cost(demo, o, sheet_change.CostInput(o.id, "sales", D(0)))


def test_sheet_change_screens(
    make_user: Callable[..., AppUser], demo: Session, as_role: Callable[..., TestClient]
) -> None:
    o, lay = _draft_layout_with_preorder(demo)
    designer = as_role("design")
    page = designer.get(f"/masterdata/layouts/{lay.id}?tab=usage").text
    assert "원지·원단 발주" in page and PAPER in page and "변경안 등록" in page
    r = designer.post(
        f"/masterdata/layouts/{lay.id}/sheet-change",
        data={"proposal": "조 4 → 3"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    ch = sheet_change.open_change(demo, lay)
    assert ch is not None
    seller = as_role("sales")
    assert "발주 변경을 처리하고 있어요" in seller.get(f"/masterdata/layouts/{lay.id}").text
    assert "처리 완료</button>" in seller.get(f"/masterdata/layouts/{lay.id}?tab=usage").text
    r = seller.post(
        f"/masterdata/layouts/{lay.id}/sheet-change/{ch.id}/resolve",
        data={"resolution": "공급사에 변경 요청", "kind_0": "sales", "amount_0": "30,000",
              "order_0": str(o.id)},
        follow_redirects=False,
    )  # fmt: skip
    assert r.status_code == 303 and ch.status == "done"
    assert "30,000" in seller.get(f"/sales/orders/{o.id}?tab=preorder").text
    assert "영업비" in seller.get("/sales/change-costs").text


# ================================================================ 3.8 거래명세표


@pytest.fixture
def shippable(make_user: Callable[..., AppUser], db: Session) -> tuple[SalesOrderLine, D]:
    """생산을 마친 고객 발주 라인과 출하 가능 수량."""
    from app.domain.costing.demo import finish_job
    from app.domain.production.demo import seed_production_demo
    from app.domain.production.models import Job
    from app.domain.production.plan_demo import seed_planning_demo
    from app.domain.shipping import service as shipping

    assert seed_demo(db) and seed_sales_demo(db)
    assert seed_production_demo(db) and seed_planning_demo(db)
    job = db.scalar(select(Job))
    assert job is not None
    finish_job(db, job)
    line = next(ln for ln in job.order.lines if ln.demand_kind == "order")
    r = next(r for r in shipping.ready_lines(db) if r.line.id == line.id)
    assert r.can_ship > 30
    return line, r.can_ship


def test_invoice_free_qty_and_charges(
    shippable: tuple[SalesOrderLine, D], db: Session, as_role: Callable[..., TestClient]
) -> None:
    from app.domain.costing import period
    from app.domain.costing import service as costing
    from app.domain.shipping import service as shipping

    line, qty = shippable
    order = db.get(SalesOrder, line.order_id)
    assert order is not None
    # 고객 발주 수량을 30 넘겨 보내면 넘는 몫은 무상으로 먼저 잡힌다
    line.qty = qty - 30
    sh = shipping.create_shipment(db, order, {line.id: qty})
    sl = sh.lines[0]
    # 견적에서 정한 별도 청구 준비비(데모 디자인비)는 출하 지시 때 저절로 들어간다 (12/24)
    auto = sum((c.amount for c in sh.charges if c.prep_kind), D(0))
    assert auto == D(300000)
    assert (sl.qty, sl.free_qty) == (qty - 30, D(30))
    assert sl.amount == costing.won((qty - 30) * line.unit_price)
    assert sum(p.qty for p in sl.picks) == qty  # 재고는 납품 + 무상
    # 영업이 나눔을 고친다: 합은 그대로
    shipping.set_free(db, sh, sl.id, D(10))
    assert (sl.qty, sl.free_qty) == (qty - 10, D(10))
    with pytest.raises(BusinessError, match="무상 수량은"):
        shipping.set_free(db, sh, sl.id, qty + 1)
    # 개발비, 3.6 고객 청구 변경 비용을 항목으로
    cost = sheet_change.add_cost(
        db, order, sheet_change.CostInput(order.id, "charge", D(50000), "원지 재발주")
    )
    assert shipping.unbilled_costs(db, order.id) == [cost]
    with pytest.raises(BusinessError, match="세부 항목"):
        shipping.add_charge(db, sh, "개발비", D(300000))
    shipping.add_charge(db, sh, "개발비", D(300000), detail="금형비")
    shipping.add_charge(db, sh, "", D(0), change_cost=cost)
    assert shipping.unbilled_costs(db, order.id) == []
    with pytest.raises(BusinessError, match="이미"):
        shipping.add_charge(db, sh, "", D(0), change_cost=cost)
    assert sh.supply == sl.amount + 350000 + auto
    # 무상 공급액은 별도 금액: 공급가액·부가세에 넣지 않는다
    assert sl.free_amount == (10 * line.unit_price).quantize(D(1)) == sh.free_amount

    page = as_role("sales").get(f"/shipping/shipments/{sh.id}").text
    assert "거래명세표 추가 항목" in page and "나누기 저장" in page and "개발비" in page

    shipping.load(db, sh)
    shipping.confirm(db, sh, None)
    with pytest.raises(BusinessError, match="출하 확정 전"):
        shipping.add_charge(db, sh, "개발비", D(1), detail="디자인비")
    month = period.month_of(clock.today())
    assert costing.revenue(db, month) == sh.supply
    assert sum(r.revenue for r in costing.pnl(db, month, "order")) == sh.supply
    inv = as_role("shipping").get(f"/shipping/shipments/{sh.id}/invoice").text
    assert "무상 (EA)" in inv and "개발비 (금형비)" in inv and "변경 비용 원지 재발주" in inv
    assert "무상 공급액" in inv and "부가세 없음" in inv
    vat = (sh.supply / 10).quantize(D(1))
    assert f"{int(sh.supply + vat):,}" in inv  # 합계 = 공급가액 + 세액 (무상 공급액 제외)


def test_invoice_follows_actual_ship_qty(
    shippable: tuple[SalesOrderLine, D], db: Session, as_role: Callable[..., TestClient]
) -> None:
    """거래명세서는 실제 출하 수량 기준 (12/23): 남은 수량까지 납품, 넘는 몫 무상."""
    from app.domain.shipping import service as shipping

    line, made = shippable
    order = db.get(SalesOrder, line.order_id)
    assert order is not None
    # 고객 발주보다 50 더 만들었다: 기본값은 고객 발주 수량이 아니라 그 라인 몫 재고 전부
    line.qty = made - 50
    r = next(r for r in shipping.ready_lines(db) if r.line.id == line.id)
    assert r.made == made and r.remaining == made - 50 and r.can_ship == made
    page = as_role("shipping").get("/shipping").text
    assert f'name="qty-{line.id}" value="{int(made)}"' in page

    sh = shipping.create_shipment(db, order, {line.id: r.can_ship})
    sl = sh.lines[0]
    assert (sl.qty, sl.free_qty) == (made - 50, D(50))
    shipping.load(db, sh)
    # 실제로는 20 덜 실었다: 무상만 줄고, 적재 표시는 그대로
    shipping.set_qty(db, sh, sl.id, made - 20)
    assert (sl.qty, sl.free_qty) == (made - 50, D(30))
    assert sum(p.qty for p in sl.picks) == made - 20
    assert all(p.loaded_at for p in sl.picks)
    # 고객 발주보다 적게 나가면 무상 없이 그 수량만 납품, 금액도 그 수량으로
    c = as_role("shipping")
    res = c.post(
        f"/shipping/shipments/{sh.id}/qty",
        data={"line_id": str(sl.id), "qty": str(int(made - 80))},
        follow_redirects=False,
    )
    assert res.status_code == 303
    db.expire_all()
    sl = shipping.get(db, sh.id).lines[0]
    assert (sl.qty, sl.free_qty) == (made - 80, D(0))
    assert sl.amount == (sl.qty * sl.unit_price).quantize(D(1))
    with pytest.raises(BusinessError, match="출하 수량을"):
        shipping.set_qty(db, sh, sl.id, D(0))
    with pytest.raises(BusinessError, match="모자라요"):
        shipping.set_qty(db, sh, sl.id, made + 10**9)
    assert "수량 저장" in c.get(f"/shipping/shipments/{sh.id}").text
    shipping.load(db, shipping.get(db, sh.id))
    shipping.confirm(db, shipping.get(db, sh.id), None)
    inv = c.get(f"/shipping/shipments/{sh.id}/invoice").text
    assert f"{int(made - 80):,}" in inv


# ================================================================ 구매 완제품 (2.2·3.2)


def test_bought_product_purchase_receive_ship(
    demo: Session, as_role: Callable[..., TestClient]
) -> None:
    from app.domain.material import service as mat
    from app.domain.sales import buy
    from app.domain.shipping import service as shipping

    box = _item(demo, BOX)
    box.procurement = "buy"
    with acting_as(Actor(user_id=None, label="test")):
        o = sales.create_order(demo, {"customer_id": box.customer_id, "due_date": clock.today()})
        ln = sales.add_order_line(demo, o, {"item_id": box.id, "qty": D(500)})
        assert [x for x in o.lines if x.parent_line_id] == []  # 구성품 없음
        with pytest.raises(BusinessError, match="1차 확정"):
            buy.purchase(demo, o, ln, partner_id=None, qty=D(500))
        sales.confirm_order(demo, o)
        assert "due" not in sales.line_tags(o, ln)
        supplier = demo.scalar(select(Partner).where(Partner.kind != "outsource"))
        assert supplier is not None
        page = as_role("sales").get(f"/sales/orders/{o.id}").text
        assert "구매 발주" in page and "발주 보내기" in page
        po = buy.purchase(demo, o, ln, partner_id=supplier.id, qty=D(500), unit_price=D(800))
    assert po.status == "sent" and po.lines[0].order_line_id == ln.id
    assert ln.status == "preparing" and buy.status(demo, ln).ordered == 500
    assert buy.defaults(demo, ln)[2] == 0
    pl = po.lines[0]
    mat.accept(demo, po, pl, [(D(500), clock.today())], mat.Actor(user_id=None))
    lot = mat.receive(demo, pl.deliveries[0], D(500), None)
    assert lot.customer_id == o.customer_id and lot.unit_cost == 800
    assert ln.status == "produced" and buy.status(demo, ln).received == 500
    assert demo.scalar(select(Notification).where(Notification.kind == "order.bought_received"))
    r = next(r for r in shipping.ready_lines(demo) if r.line.id == ln.id)
    assert r.can_ship == 500
    sh = shipping.create_shipment(demo, o, {ln.id: D(500)})
    shipping.load(demo, sh)
    shipping.confirm(demo, sh, None)
    assert ln.status == "shipped" and sh.lines[0].cost_amount == 400000


# ================================================================ 3.7 고객 디자인팀 포털


def test_design_team_portal(make_user: Callable[..., AppUser], demo: Session) -> None:
    from app.domain.sales import design_team
    from app.web.portal.main import app as portal_app

    user = make_user(roles=("partner_design",), partner=True)
    make_user(roles=("design",))  # 알림 받을 디자인부 (빈 DB에서도 받는 사람이 있게)
    team = demo.get(Partner, user.partner_id)
    box = _item(demo, BOX)
    assert team is not None and box.customer_id
    with pytest.raises(Exception, match="디자인팀"):
        design_team.items(demo, team.id)  # 구분이 디자인이 아니면 못 본다
    team.kind, team.customer_id = "design", box.customer_id
    other = demo.scalar(select(Item).where(Item.customer_id != box.customer_id))
    demo.flush()

    def override() -> Iterator[Session]:
        sp = demo.begin_nested()
        try:
            yield demo
            if sp.is_active:
                sp.commit()
        except Exception:
            if sp.is_active:
                sp.rollback()
            raise

    c = TestClient(portal_app)
    login(c, user)
    c.headers["X-CSRF-Token"] = csrf_of(c.get("/").text)
    portal_app.dependency_overrides[get_db] = override
    try:
        page = c.get("/design").text
        assert box.code in page and "디자인" in page
        if other is not None:
            assert other.code not in page
            assert c.get(f"/design/items/{other.id}").status_code == 404
        before = design_team.versions(demo, box)
        top = max((d.vendor_ver for d in before), default=0)
        r = c.post(
            f"/design/items/{box.id}/upload",
            data={"note": "앞면 로고 교체"},
            files={"file": ("box.ai", b"data", "application/postscript")},
            follow_redirects=False,
        )
        assert r.status_code == 303
        d = design_team.versions(demo, box)[0]
        assert (d.vendor_ver, d.edit_ver, d.source, d.status) == (top + 1, 0, "customer", "sent")
        assert demo.scalar(select(Notification).where(Notification.kind == "design.team"))
        assert "컨펌</button>" in c.get(f"/design/items/{box.id}").text
        fid = d.proofs[0].file_id
        assert c.get(f"/design/files/{fid}").content == b"data"
        r = c.post(f"/design/{d.id}/reply", data={"result": "confirmed"}, follow_redirects=False)
        assert r.status_code == 303
        demo.refresh(d)
        assert d.status == "confirmed" and d.confirmed_by_name == "테스트 사용자"
        # 확정은 사내 디자인부만: 포털에는 확정 경로가 없다
        assert c.post(f"/design/{d.id}/fix").status_code in (404, 405)
        demo.refresh(d)
        assert d.status == "confirmed"
    finally:
        portal_app.dependency_overrides.pop(get_db, None)


def test_partner_master_design_needs_customer(demo: Session) -> None:
    from app.web.erp.masters import specs

    with pytest.raises(BusinessError, match="연결 고객"):
        specs._partner_values({"kind": "design"})
    assert specs._partner_values({"kind": "supply", "customer_id": 3})["customer_id"] is None


# ================================================================ 품목별 손익 단 면적 비교 (2.6)


def test_pnl_by_item_side_area_compare(
    make_user: Callable[..., AppUser], db: Session, as_role: Callable[..., TestClient]
) -> None:
    from app.domain.costing import period
    from app.domain.costing import service as costing
    from app.domain.costing.demo import finish_job
    from app.domain.shipping import service as shipping
    from tests.integration import builder as b

    w = b.world(db)
    a = b.product(w, "A 큰 박스", steps=b.OFFSET_STEPS, sheet_item=w.paper, blank=(500, 520))
    s = b.product(w, "B 작은 박스", steps=b.OFFSET_STEPS, sheet_item=w.paper, blank=(250, 260))
    a.length, a.width, a.height = D(300), D(200), D(200)  # 단 면적 0.2㎡ vs 0.06㎡
    b.confirm(w, a, s)
    lay = b.layout(w, [(a, 1), (s, 2)], sheet_item=w.paper)
    b.design(w, a)
    b.design(w, s)
    o = b.order(w, [(a, 1000, 300), (s, 1500, 150)], layout_of={a.id: lay, s.id: lay})
    (job,) = b.jobs_of(w, o)
    finish_job(db, job)
    ia = next(i for i in costing.job_cost(db, job).items if i.ji.item_id == a.id)
    assert ia.compare_unit_cost is not None and ia.compare_unit_cost > ia.unit_cost
    sh = shipping.create_shipment(db, o, {ln.id: ln.qty for ln in o.lines})
    shipping.load(db, sh)
    shipping.confirm(db, sh, None)
    rows = {r.key: r for r in costing.pnl(db, period.month_of(clock.today()), "item")}
    ra, rs = rows[str(a.id)], rows[str(s.id)]
    assert ra.compared and rs.compared
    assert ra.compare_cost > ra.cost and rs.compare_cost < rs.cost  # 큰 박스가 더 진다
    assert abs(ra.compare_cost - ia.compare_unit_cost * 1000) <= 1  # 비교 개당 원가 × 출하
    page = as_role("finance").get("/costing/pnl?by=item").text
    assert "단 면적 기준 원가" in page and "A 큰 박스" in page


# ================================================================ 고객 거래 조건 (12/14)


def test_customer_trade_terms(
    shippable: tuple[SalesOrderLine, D], db: Session, as_role: Callable[..., TestClient]
) -> None:
    from app.domain.shipping import service as shipping

    line, qty = shippable
    order = db.get(SalesOrder, line.order_id)
    assert order is not None
    cust = order.customer
    assert cust.tax_type == "taxable"  # 기본 과세
    # 화면에서 세금형태·세금발행일·결제조건·마감일을 넣는다
    page = as_role("sales").get(f"/masterdata/customers/{cust.id}").text
    for label in ("세금형태", "세금발행일", "결제조건", "마감일", "납품 주소"):
        assert label in page
    r = as_role("sales").post(
        f"/masterdata/customers/{cust.id}",
        data={
            "code": cust.code,
            "name": cust.name,
            "tax_type": "zero",
            "tax_issue": "월말",
            "payment_terms": "익월 말 현금",
            "closing_day": "25",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    assert cust.closing_day == "25"
    assert (cust.tax_type, cust.tax_issue, cust.payment_terms) == ("zero", "월말", "익월 말 현금")
    # 출하 납품처 기본값은 첫 납품 주소, 없으면 고객 주소
    db.execute(delete(CustomerAddress).where(CustomerAddress.customer_id == cust.id))
    cust.address = "서울 본사"
    assert md.delivery_to(db, cust)[0] == "서울 본사"
    for address in ("경기 화성 물류센터 3번 도크", "충북 청주 2공장"):
        db.add(CustomerAddress(customer_id=cust.id, address=address))
        db.flush()
    sh = shipping.create_shipment(db, order, {line.id: min(qty, line.qty)})
    assert sh.ship_to == "경기 화성 물류센터 3번 도크"
    shipping.load(db, sh)
    shipping.confirm(db, sh, None)
    # 영세: 세액 0
    inv = as_role("shipping").get(f"/shipping/shipments/{sh.id}/invoice").text
    assert "세액 (영세 0%)" in inv
    assert md.vat_of(cust, D(1000)) == (0, D(0))
    cust.tax_type = "taxable"
    assert md.vat_of(cust, D(1005)) == (10, D(100))


def test_invoice_prep_fees(
    shippable: tuple[SalesOrderLine, D], db: Session, as_role: Callable[..., TestClient]
) -> None:
    """별도 청구 준비비 → 첫 출하 거래명세서 개발비 (12/24): 저절로, 한 번만, 빼면 다시 넣는다."""
    from app.domain.shipping import service as shipping

    line, qty = shippable
    order = db.get(SalesOrder, line.order_id)
    assert order is not None
    # 항목을 골라 더한 준비비 (12/26): 샘플비도 개발비 줄로
    rows = [("design", D(200000)), ("die", D(50000)), ("sample", D(30000))]
    sales.set_order_prep(db, order, line, None, "separate", rows)
    assert {(x.kind, x.amount) for x in shipping.unbilled_prep(db, order.id)} >= {
        ("design", D(200000)),
        ("die", D(50000)),
        ("sample", D(30000)),
    }
    sh = shipping.create_shipment(db, order, {line.id: qty})
    mine = {c.prep_kind: c for c in sh.charges if c.order_line_id == line.id}
    assert set(mine) == {"design", "die", "sample"}
    c = mine["design"]
    assert (c.description, c.amount) == ("개발비", D(200000))
    assert c.detail is not None and "디자인비" in c.detail and line.item.name in c.detail
    assert mine["sample"].detail is not None and "샘플비" in mine["sample"].detail
    assert shipping.unbilled_prep(db, order.id) == []
    # 넣은 칸은 고객 발주에서 못 고친다
    with pytest.raises(BusinessError, match="이미 거래명세서"):
        sales.set_order_prep(db, order, line, {"die": D(1)}, None)
    with pytest.raises(BusinessError, match="이미 거래명세서"):  # 표에서 빼도 안 된다
        sales.set_order_prep(db, order, line, None, None, rows[:2])
    # 빼면 다시 넣을 수 있다 (명세서 화면의 [개발비로 넣기])
    shipping.remove_charge(db, sh, mine["die"].id)
    page = as_role("sales").get(f"/shipping/shipments/{sh.id}").text
    assert "개발비로 넣기" in page and f'name="order_line_id" value="{line.id}"' in page
    r = as_role("sales").post(
        f"/shipping/shipments/{sh.id}/charges",
        data={"order_line_id": str(line.id), "prep_kind": "die"},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text[:300]
    db.refresh(sh)
    assert any(c.prep_kind == "die" and c.amount == D(50000) for c in sh.charges)
    with pytest.raises(BusinessError, match="이미 넣은"):
        shipping.add_charge(db, sh, "", D(0), prep_due=prep.Due(line, "die", D(50000)))
    # 출하를 취소하면 다음 출하 명세서에 다시 들어간다
    shipping.cancel(db, sh)
    left = {x.kind for x in shipping.unbilled_prep(db, order.id) if x.line.id == line.id}
    assert left == {"design", "die", "sample"}
