"""준비비 한 번 (12/24)과 재수주 불러오기.

- 준비비 세 칸(디자인비·목형비·박·수지판비): 새로 만들 것만 기준 단가, 판에 하나인 칸은 첫 제품만
- 견적 → 수주로 그대로, 디자인 확정 때 영업 값과 다를 때만 알림
- 지난 수주 불러오기: 단가 기본값(유효 견적 구간 → 직전 수주)과 바뀐 것 표시
"""

from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core.auth.models import AppUser
from app.core.notify import Notification
from app.domain.masterdata.models import PrepRate
from app.domain.sales import prep, reorder
from app.domain.sales import service as sales
from app.domain.sales.models import Design
from tests.integration import builder as b
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db
FOIL_STEPS: list[b.Step] = [*b.OFFSET_STEPS[:2], ("OP03", "GOLD", None), *b.OFFSET_STEPS[2:]]


def _rates(db: Session) -> None:
    db.add_all(
        [
            PrepRate(kind="design", amount=D(300000)),
            PrepRate(kind="die", amount=D(150000)),
            PrepRate(kind="plate", amount=D(80000)),
            PrepRate(kind="plate", amount=D(1), is_active=False),  # 사용 안 함은 안 쓴다
        ]
    )
    db.flush()


def test_prep_defaults_only_for_new_and_first_on_plate(db: Session) -> None:
    w = b.world(db)
    _rates(db)
    box = b.product(w, "준비비 박스", steps=FOIL_STEPS, sheet_item=w.paper)
    insert = b.product(
        w, "준비비 속지", category="I", steps=FOIL_STEPS, sheet_item=w.paper, sellable=True
    )
    b.confirm(w, box, insert)
    lay = b.layout(w, [(box, 1), (insert, 1)], sheet_item=w.paper)
    q = sales.create_quote(db, {"customer_id": w.cust.id})
    la = sales.add_quote_line(db, q, box.id, lay.id, tiers="1,000")
    lb = sales.add_quote_line(db, q, insert.id, lay.id, tiers="1,000")
    # 박스: 디자인·목형·박판(금박 한 칸) 모두 새로. 속지: 디자인만 (목형·판은 판의 첫 제품에)
    assert prep.fees(la) == {"design": D(300000), "die": D(150000), "plate": D(80000)}
    assert prep.fees(lb) == {"design": D(300000)}  # 0원 항목은 줄에 두지 않는다 (12/26)
    assert la.prep_cost == D(530000) and not la.prep_manual

    # 영업이 고친 줄은 다시 채우지 않는다
    sales.set_quote_prep(db, q, lb, {"design": D(0)}, "free")
    assert lb.prep_manual and lb.prep_billing == "free" and lb.prep_cost == 0
    sales.refresh_prep(db, q)
    assert prep.fee(lb, "design") == 0

    # 컨펌된 디자인이 있으면 디자인비 0원
    b.design(w, box)
    q2 = sales.create_quote(db, {"customer_id": w.cust.id})
    l2 = sales.add_quote_line(db, q2, box.id, lay.id, tiers="1,000")
    assert prep.fee(l2, "design") == 0 and prep.fee(l2, "die") == D(150000)

    # 단가 포함이면 산출 원가에 들어간다
    before = la.tiers[0].total_cost
    sales.set_quote_prep(db, q, la, {}, "included")
    assert la.tiers[0].total_cost == before + D(530000)

    # 참고 값: 디자인부 디자인비
    d = sales.create_design(db, {"item_id": insert.id, "design_fee": D(120000)})
    refs = prep.refs(db, insert, lay)
    assert any(
        r.kind == "design" and r.amount == D(120000) and d.ver_label in r.source for r in refs
    )

    # 견적 → 수주: 세 칸·청구 방식을 그대로
    o = sales.quote_to_order(db, q, {la.id: la.tiers[0].id, lb.id: lb.tiers[0].id})
    by_item = {ln.item_id: ln for ln in o.lines if ln.demand_kind == "order"}
    assert prep.fees(by_item[box.id]) == prep.fees(la)
    assert by_item[box.id].prep_billing == "included"
    assert by_item[insert.id].prep_billing == "free"
    assert by_item[box.id].spec_rev == box.spec_rev


def test_order_without_quote_gets_defaults(db: Session) -> None:
    w = b.world(db)
    _rates(db)
    box = b.product(w, "견적 없는 박스", steps=b.OFFSET_STEPS, sheet_item=w.paper)
    b.confirm(w, box)
    o = b.order(w, [(box, 1000, 500)], confirm_now=False)
    (ln,) = [x for x in o.lines if x.demand_kind == "order"]
    assert prep.fees(ln) == {"design": D(300000), "die": D(150000)}
    assert ln.prep_billing == "separate"
    sales.set_order_prep(db, o, ln, {"die": D(0)}, "free")
    assert prep.fee(ln, "die") == 0 and ln.prep_billing == "free"


def test_fix_design_tells_sales_only_when_fee_differs(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = b.world(db)
    _rates(db)
    staff = db.scalar(select(AppUser).where(AppUser.login == "it-staff"))
    assert staff is not None
    monkeypatch.setattr(sales, "_design_sales_users", lambda _db, _d: [staff.id])
    same = b.product(w, "같은 디자인비", steps=b.OFFSET_STEPS, sheet_item=w.paper)
    other = b.product(w, "다른 디자인비", steps=b.OFFSET_STEPS, sheet_item=w.paper)
    b.confirm(w, same, other)
    b.order(w, [(same, 1000, 500), (other, 1000, 500)], confirm_now=False)  # 디자인비 300,000

    def fees_told() -> list[str]:
        return list(db.scalars(select(Notification.title).where(Notification.kind == "design_fee")))

    for item, fee in ((same, D(300000)), (other, D(250000))):
        b.design(w, item)
        d = db.scalar(select(Design).where(Design.item_id == item.id))
        assert d is not None
        sales.fix_design(db, d, fee)
    told = fees_told()
    assert len(told) == 1 and "250,000" in told[0]


def test_reorder_from_last_order(
    client: TestClient,  # noqa: F811
    db: Session,
) -> None:
    w = b.world(db)
    box = b.product(w, "재수주 박스", steps=b.OFFSET_STEPS, sheet_item=w.paper)
    b.confirm(w, box)
    b.design(w, box)
    last = b.order(w, [(box, 1000, 500)], confirm_now=False)
    o = sales.create_order(db, {"customer_id": w.cust.id})
    (c,) = [x for x in reorder.candidates(db, o) if x.line.item_id == box.id]
    assert c.order.id == last.id and c.changes == []
    page = ok(client, f"/sales/orders/{o.id}")
    assert "지난 수주 불러오기" in page and f'name="pick-{c.line.id}"' in page

    # 사양이 바뀌면 표시
    box.spec_rev += 1
    db.flush()
    (c,) = [x for x in reorder.candidates(db, o) if x.line.item_id == box.id]
    assert any("사양" in ch for ch in c.changes)

    # 단가 ②: 직전 수주
    p = reorder.default_price(db, w.cust.id, box.id, D(2000))
    assert p is not None and p.amount == D(500) and last.code in p.source

    # 단가 ①: 유효한 견적의 그 수량 구간 (2,000개 → 1,000개 구간)
    q = sales.create_quote(db, {"customer_id": w.cust.id})
    ql = sales.add_quote_line(db, q, box.id, tiers="1,000 / 3,000")
    t1000 = next(t for t in ql.tiers if t.qty == 1000)
    sales.set_tier_price(db, q, t1000, D(450))
    sales.transition_quote(db, q, "send")
    p = reorder.default_price(db, w.cust.id, box.id, D(2000))
    assert p is not None and p.amount == D(450) and q.code in p.source and "1,000개" in p.source

    # 화면에서 불러오기: 수량·납기만
    r = client.post(
        f"/sales/orders/{o.id}/reorder",
        data={f"pick-{c.line.id}": "on", f"qty-{c.line.id}": "2,000"},
    )
    assert r.status_code == 200, r.text[:300]
    db.refresh(o)
    (new,) = [x for x in o.lines if x.demand_kind == "order"]
    assert (new.item_id, new.qty, new.unit_price) == (box.id, D(2000), D(450))
    assert new.layout_id == box.base_layout_id and new.design_id is not None
    assert prep.fee(new, "design") == 0  # 디자인이 그대로 → 0원
    assert reorder.candidates(db, o) == [] or all(
        x.line.item_id != box.id for x in reorder.candidates(db, o)
    )


def test_prep_screens(
    client: TestClient,  # noqa: F811
    db: Session,
) -> None:
    w = b.world(db)
    _rates(db)
    page = ok(client, "/masterdata/prep-rates")
    assert "준비비 기준 단가" in page and "디자인비" in page
    box = b.product(w, "화면 박스", steps=b.OFFSET_STEPS, sheet_item=w.paper)
    b.confirm(w, box)
    q = sales.create_quote(db, {"customer_id": w.cust.id})
    ln = sales.add_quote_line(db, q, box.id, tiers="1,000")
    sales.create_design(db, {"item_id": box.id, "design_fee": D(120000)})
    page = ok(client, f"/sales/quotes/{q.id}?step=3")
    assert f'id="prep-{ln.id}"' in page and "이 값 쓰기" in page and "디자인부" in page
    r = client.post(
        f"/sales/quotes/{q.id}/lines/{ln.id}/prep",
        data={  # 준비비 표 (12/26): 항목을 골라 더한다. 빈 줄은 건너뛴다
            "prep_rows": "1",
            "prep_kind": ["design", "sample", ""],
            "prep_amount": ["120,000", "50000", "10"],
            "prep_billing": "separate",
        },
    )
    assert r.status_code == 200, r.text[:300]
    db.refresh(ln)
    assert prep.fees(ln) == {"design": D(120000), "sample": D(50000)}
    assert ln.prep_manual and ln.prep_cost == D(170000)
    page = ok(client, f"/sales/quotes/{q.id}?step=3")
    assert "+ 준비비 항목" in page and ">샘플비</option>" in page
    # [이 값 쓰기]는 한 항목만, 표에서 뺀 항목은 없어진다
    r = client.post(f"/sales/quotes/{q.id}/lines/{ln.id}/prep", data={"fee-die": "30000"})
    db.refresh(ln)
    assert prep.fees(ln) == {"design": D(120000), "sample": D(50000), "die": D(30000)}
    data = {"prep_rows": "1", "prep_kind": ["sample"], "prep_amount": ["50000"]}
    client.post(f"/sales/quotes/{q.id}/lines/{ln.id}/prep", data=data)
    db.refresh(ln)
    assert prep.fees(ln) == {"sample": D(50000)}
    r = client.post(f"/sales/quotes/{q.id}/lines/{ln.id}/prep", data={"fee-die": "abc"})
    assert r.status_code >= 400
    bad = {"prep_rows": "1", "prep_kind": ["nope"], "prep_amount": ["1"]}
    assert client.post(f"/sales/quotes/{q.id}/lines/{ln.id}/prep", data=bad).status_code >= 400
    twice = {"prep_rows": "1", "prep_kind": ["etc", "etc"], "prep_amount": ["1", "2"]}
    assert client.post(f"/sales/quotes/{q.id}/lines/{ln.id}/prep", data=twice).status_code >= 400
