"""수주 단계 (12/15): 1차 확정 → 디자인 확정 → 목형 확정 → 납기 확정 → 생산 확정."""

import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.sales import service as svc
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Design, SalesOrder
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처
from tests.service.test_release import ready_specs

pytestmark = pytest.mark.db


def _current(page: str) -> str:
    m = re.search(
        r'class="step is-current"[^>]*aria-current="step"[^>]*>\s*'
        r'<span class="step-no">\d</span>([^<]+)<',
        page,
        re.S,
    )
    assert m, "지금 단계 표시가 없어요"
    return m.group(1).strip()


def test_order_steps_flow(client: TestClient, db: Session) -> None:  # noqa: F811
    assert seed_sales_demo(db)
    ready_specs(db)  # 박스 인쇄 사양·칼사이즈, 속지 칼사이즈 확정 (12/18)
    o = db.scalar(select(SalesOrder))
    assert o is not None and o.status == "draft"
    steps = svc.order_steps(o)
    assert [s.label for s in steps] == list(svc.ORDER_STEPS.values())
    assert svc.order_step_now(steps) == 1
    client.cookies.set("gp-order-view", "tabs")  # 단계 표시줄은 '단계 탭' 보기에 (12/26)
    page = ok(client, f"/sales/orders/{o.id}")
    assert "수주 단계" in page and _current(page) == "1차 확정" and "1차 확정 →" in page
    assert "① 1차 확정" in ok(client, "/sales/orders")

    # 1차 확정 → 디자인 확정 차례 (속지 디자인 컨펌 전)
    r = client.post(f"/sales/orders/{o.id}/confirm", follow_redirects=False)
    assert r.status_code == 303 and o.status == "confirmed"
    steps = svc.order_steps(o)
    assert steps[0].complete and svc.order_step_now(steps) == 2
    design_step = steps[1]
    assert design_step.lines and len(design_step.done) < len(design_step.lines)
    page = ok(client, f"/sales/orders/{o.id}")
    assert _current(page) == "디자인 확정" and design_step.count in page

    # 디자인 컨펌 → 목형(판 구성)은 데모에서 확정돼 있어 납기 확정 차례
    d = db.scalar(select(Design).where(Design.code == "I001050005100-D01-00"))
    assert d is not None
    client.post(
        f"/sales/designs/{d.id}/confirm",
        data={"confirmed_by_name": "김담당"},
        follow_redirects=False,
    )
    db.refresh(o)
    # 인쇄 사양 확정은 판에 하나 (12/24 판 먼저 구조): 데모 박스·속지는 한 판이라 박스 쪽에서
    # 이미 확정한 판의 인쇄 사양을 속지도 쓴다 → 고객 컨펌으로 디자인 확정 단계가 끝난다
    assert svc.order_steps(o)[1].complete
    svc.fix_design(db, d)
    steps = svc.order_steps(o)
    assert steps[1].complete and steps[2].complete and svc.order_step_now(steps) == 4
    page = ok(client, f"/sales/orders/{o.id}")
    assert _current(page) == "납기 확정" and "/due-confirm" in page
    box = next(ln for ln in o.lines if ln.parent_line_id is None)
    r = client.post(
        f"/sales/orders/{o.id}/lines/{box.id}/due-confirm",
        headers={"HX-Request": "true", "HX-Target": "tab"},
    )
    assert r.status_code == 200 and _current(r.text) == "생산 확정"
    # 다른 단계도 연다
    for n, label in svc.ORDER_STEPS.items():
        page = ok(client, f"/sales/orders/{o.id}?tab=lines&step={n}")
        assert _current(page) == label
    # 다른 탭에도 표시줄은 있고 단계 카드는 없다
    jobs = ok(client, f"/sales/orders/{o.id}?tab=jobs")
    assert "수주 단계" in jobs and "지금 할 단계" not in jobs


def test_order_views_and_one_save(client: TestClient, db: Session) -> None:  # noqa: F811
    """수주 품목 탭 (12/26 견적처럼): 보기 세 가지(쿠키) + 줄 칸·준비비·기본 정보를 [저장] 한 번."""
    from app.domain.sales import prep

    assert seed_sales_demo(db)
    o = db.scalar(select(SalesOrder))
    assert o is not None and o.status == "draft"
    page = ok(client, f"/sales/orders/{o.id}")
    assert 'class="q-stack"' in page and 'id="o-save"' in page and "더 보기" in page
    assert 'class="q-split"' in ok(client, f"/sales/orders/{o.id}?view=split")
    assert 'class="q-split"' in ok(client, f"/sales/orders/{o.id}")  # 기억
    assert 'class="step is-current"' in ok(client, f"/sales/orders/{o.id}?view=tabs")
    ln = next(x for x in o.lines if x.demand_kind == "order")
    hx = {"HX-Request": "true", "HX-Target": "tab"}
    r = client.post(
        f"/sales/orders/{o.id}/save",
        data={
            f"ln-{ln.id}": "1",
            f"qty-{ln.id}": "2,000",
            f"price-{ln.id}": "1,234",
            f"due-{ln.id}": "2027-02-01",
            f"split-shown-{ln.id}": "1",
            f"split-{ln.id}": "on",
            f"l{ln.id}_prep_rows": "1",
            f"l{ln.id}_prep_kind": ["design", "sample"],
            f"l{ln.id}_prep_amount": ["300000", "30000"],
            f"l{ln.id}_prep_billing": "separate",
            "due_date": "2027-02-05",
            "customer_po": "PO-1",
            "note": "한 번 저장",
        },
        headers=hx,
    )
    assert r.status_code == 200, r.text[:300]
    db.expire_all()
    assert ln.qty == 2000 and ln.unit_price == 1234 and str(ln.due_date) == "2027-02-01"
    assert ln.split_delivery
    assert prep.fees(ln) == {"design": 300000, "sample": 30000}
    assert o.note == "한 번 저장" and o.customer_po == "PO-1"
    # 아무것도 안 바꾸면 그대로, 분할 납품 칸을 풀면 꺼진다
    r = client.post(
        f"/sales/orders/{o.id}/save",
        data={f"ln-{ln.id}": "1", f"qty-{ln.id}": "2000", f"split-shown-{ln.id}": "1"},
        headers=hx,
    )
    db.expire_all()
    assert r.status_code == 200 and not ln.split_delivery and ln.qty == 2000
    # [더 보기]의 판·디자인 양식은 분할 납품을 건드리지 않는다
    ln.split_delivery = True
    db.flush()
    r = client.post(f"/sales/orders/{o.id}/lines/{ln.id}", data={"qty": "2000"}, headers=hx)
    db.expire_all()
    assert r.status_code == 200 and ln.split_delivery
