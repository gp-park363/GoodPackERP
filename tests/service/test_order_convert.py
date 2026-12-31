"""발주서 전환 (12/30 흐름 개편 3a, 문서 14.13): 확정 견적 + 확정 칼선 안 + 납기 → 발주서.
판 코드·제품 코드는 전환 때 확정, 줄 단가 = 확정 단가, 같은 판이 있으면 그 판."""

import io
from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core.errors import BusinessError
from app.domain.masterdata import dielines
from app.domain.masterdata import service as md
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Customer, Item
from app.domain.sales import die_files
from app.domain.sales import order_convert as oc
from app.domain.sales import quote_sheet as qs
from app.domain.sales import service as sales
from app.domain.sales.models import Quote
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db

DUE = date(2027, 1, 20)


def _quote(db: Session) -> Quote:
    seed_demo(db)
    cust = db.scalar(select(Customer).where(Customer.code == "00105"))
    paper = db.scalar(select(Item).where(Item.code == "PSCB350"))
    assert cust is not None and paper is not None
    q = qs.register_quote(
        db,
        {"customer_id": cust.id, "default_tiers": "1,000 / 3,000"},
        [
            {"name": "선물 상자", "length": "200", "width": "150", "height": "80"},
            {"name": "속 상자", "length": "100", "width": "80", "height": "40"},
        ],
        dieline={"title": "", "note": ""},
    )
    gift, inner = (b.item for b in q.boxes)
    opt = qs.add_option(db, q)
    qs.update_option(
        db,
        q,
        opt,
        {
            "production_type": "paper",
            "sheet_item_id": paper.id,
            "sheet_length": 788,
            "sheet_width": 545,
            "print_method": "offset",
            "front_colors": 4,
        },
        boxes=[(gift.id, 2), (inner.id, 4)],
    )
    sales.transition_quote(db, q, "send")
    qs.confirm(db, q, {opt.id: {gift.id: 3000, inner.id: 6000}})
    return q


def _confirm_dieline(db: Session, q: Quote, ups: dict[int, int]) -> None:
    ds = dielines.of_quote(db, q.id)
    assert ds is not None
    dl = (dielines.live(ds) or [dielines.add_dieline(db, ds)])[0]
    dielines.update_dieline(db, dl, {"ups": ups, "blank_length": "640", "blank_width": "480"})
    die_files.add(db, dl, "layout", die_files.store(db, io.BytesIO(b"l"), "plan.dxf"))
    dielines.confirm_set(db, ds)


def test_convert_new_products(db: Session) -> None:
    q = _quote(db)
    gift, inner = (b.item for b in q.boxes)
    (opt,) = [o for o in q.options if o.chosen]
    # 칼선 안을 확정하기 전에는 막는다
    (p,) = oc.plan(db, q)
    assert p.dieline is None and "칼선 작업" in p.notes[0]
    with db.begin_nested(), pytest.raises(BusinessError, match="칼선 안을 골라"):
        oc.order_from_quote(db, q, due_date=DUE)
    # 목형실: 선물 2조 · 속 3조 (견적은 4조) → 보이기만
    _confirm_dieline(db, q, {gift.id: 2, inner.id: 3})
    (p,) = oc.plan(db, q)
    assert p.dieline is not None and p.plate is None
    assert any("견적 4조 · 칼선 3조" in n for n in p.notes)
    assert [b.code_default for b in p.boxes] == ["new", "new"]
    with db.begin_nested(), pytest.raises(BusinessError, match="납기"):
        oc.order_from_quote(db, q, due_date=None)

    o = oc.order_from_quote(db, q, due_date=DUE)
    assert q.status == "won" and o.quote_id == q.id and o.status == "draft"
    assert o.due_date == DUE
    tops = [ln for ln in o.lines if ln.demand_kind == "order"]
    assert [ln.item_id for ln in tops] == [gift.id, inner.id]
    assert [ln.qty for ln in tops] == [3000, 6000]
    obs = {ob.item_id: ob for ob in opt.boxes}
    assert all(ln.unit_price == obs[ln.item_id].confirmed_price for ln in tops)
    # 제품 코드 확정 (임시 코드 → 정식), 판 = 칼선 안 + 안 사양, 정식 판 코드
    assert gift.status != "quote" and not gift.code.startswith(q.code)
    lay = tops[0].layout
    assert lay is not None and tops[1].layout_id == lay.id
    assert lay.dieline_id == p.dieline.id and not lay.code_pending
    assert lay.sheet_item_id == opt.sheet_item_id and lay.front_colors == 4
    assert {ln.item_id: ln.up for ln in lay.lines} == {gift.id: 2, inner.id: 3}
    assert lay.blank_length == 640 and lay.status == "confirmed"
    assert gift.base_layout_id == lay.id
    assert [r.process_code for r in md.plate_routing_lines(db, lay.id)] == [
        pr.process_code for pr in opt.processes if pr.item_id is None
    ]
    # 견적에서 온 줄 (3a): 수량·단가는 견적에서, 뺄 수 없음, 납기는 고침
    top = tops[0]
    assert top.option_box_id == obs[top.item_id].id
    for values in ({"qty": 5000}, {"unit_price": top.unit_price + 1}):
        with db.begin_nested(), pytest.raises(BusinessError, match="견적에서 온 줄"):
            sales.update_order_line(db, o, top, values)
    with db.begin_nested(), pytest.raises(BusinessError, match="뺄 수 없어요"):
        sales.delete_order_line(db, o, top)
    sales.update_order_line(db, o, top, {"qty": top.qty, "due_date": date(2027, 1, 15)})
    assert top.due_date == date(2027, 1, 15)
    # 한 견적은 한 번만
    with db.begin_nested(), pytest.raises(BusinessError, match="발주서 SO-"):
        oc.order_from_quote(db, q, due_date=DUE)
    # 발주서를 취소하면 견적은 다시 확정 → 다시 전환 (판은 같은 판)
    sales.cancel_order(db, o, "고객 수량 변경")
    assert q.status == "confirmed"
    o = oc.order_from_quote(db, q, due_date=DUE)
    assert o.lines[0].layout_id == lay.id and q.status == "won"
    # 발주서 확정 (코드는 이미 붙음) → 납기 확정 + 할 일 (4-1)
    sales.confirm_order(db, o)
    assert o.status == "confirmed"
    tops = [ln for ln in o.lines if ln.demand_kind == "order"]
    assert all(ln.due_confirmed_at is not None for ln in tops)
    from app.domain.board.models import BoardPost
    from app.domain.material import preorder
    from app.domain.sales import order_tasks
    from app.domain.sales.models import DesignRequest

    req = db.scalar(select(DesignRequest).where(DesignRequest.order_id == o.id))
    assert req is not None and req.status == "submitted"
    assert {ri.item_id for ri in req.items} == {gift.id, inner.id}
    assert lay.dieline is not None and lay.dieline.die_requested_at is not None
    sheet = preorder.preorders(db, o.id)
    assert [r.item_id for r in sheet] == [opt.sheet_item_id] and sheet[0].gross_qty == 2000
    post = db.scalar(
        select(BoardPost).where(BoardPost.entity == "sales_order", BoardPost.entity_id == o.id)
    )
    assert post is not None and post.title.startswith("생산 오더") and post.depts == ["planning"]
    t = {x.key: x for x in order_tasks.tasks(db, o)}
    assert t["design"].tone == "wait" and t["design"].links[0][0] == req.code
    assert "의뢰함" in t["die"].state and t["sheet"].state == "초안 (발주 전)"
    assert t["production"].state.startswith("생산관리 확인 대기")


def test_same_plate_is_reused(db: Session) -> None:
    q = _quote(db)
    gift, inner = (b.item for b in q.boxes)
    _confirm_dieline(db, q, {gift.id: 2, inner.id: 4})
    (opt,) = [o for o in q.options if o.chosen]
    o = oc.order_from_quote(db, q, due_date=DUE)
    lay = o.lines[0].layout
    assert lay is not None
    # 같은 칼선 안·같은 사양이면 그 판, 사양이 다르면 새 판
    assert oc.same_plate(db, opt, lay.dieline) == lay
    opt.front_colors = 2
    assert oc.same_plate(db, opt, lay.dieline) is None


def test_convert_screen(client: TestClient, db: Session) -> None:  # noqa: F811
    q = _quote(db)
    gift, inner = (b.item for b in q.boxes)
    _confirm_dieline(db, q, {gift.id: 2, inner.id: 4})
    sheet = ok(client, f"/sales/quotes/{q.id}")
    assert f'href="/sales/quotes/{q.id}/convert"' in sheet and "발주서로 전환" in sheet
    page = ok(client, f"/sales/quotes/{q.id}/convert")
    (opt,) = [o for o in q.options if o.chosen]
    assert f'name="dl-{opt.id}"' in page and f'name="code-{gift.id}"' in page
    assert "새 판" in page and 'name="customer_po"' not in page
    r = client.post(
        f"/sales/quotes/{q.id}/convert",
        data={"due_date": "2027-01-20", f"code-{gift.id}": "new"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"].startswith("/sales/orders/")
    assert q.status == "won"
    sheet = ok(client, f"/sales/quotes/{q.id}")
    assert "발주서 SO-" in sheet and f'href="/sales/quotes/{q.id}/convert"' not in sheet


def test_reorder_uses_plate_and_quote_price(db: Session) -> None:
    from app.domain.sales import reorder

    q = _quote(db)
    gift, inner = (b.item for b in q.boxes)
    _confirm_dieline(db, q, {gift.id: 2, inner.id: 4})
    first = oc.order_from_quote(db, q, due_date=DUE)
    sales.confirm_order(db, first)
    lay = first.lines[0].layout
    (opt,) = [o for o in q.options if o.chosen]
    ob = next(b for b in opt.boxes if b.item_id == gift.id)
    # 재발주: 새 발주서에서 지난 발주서 불러오기 → 같은 판, 견적 단가
    o = sales.create_order(db, {"customer_id": q.customer_id, "due_date": DUE})
    cands = {c.line.item_id: c for c in reorder.candidates(db, o)}
    assert gift.id in cands
    made = reorder.add_from_last(db, o, [reorder.Pick(cands[gift.id].line.id, Decimal(3000))])
    ((line, src),) = made
    assert line.layout_id == lay.id and line.unit_price == ob.confirmed_price
    assert "확정 단가" in src and line.option_box_id is None  # 재발주 줄은 고칠 수 있다
    p = reorder.default_price(db, q.customer_id, gift.id, Decimal(9000))
    assert p is not None and "9,000개로 계산" in p.source and p.amount < ob.confirmed_price
