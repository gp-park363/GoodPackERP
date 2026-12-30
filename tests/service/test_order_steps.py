"""발주서 단계 (12/15): 1차 확정 → 디자인 확정 → 목형 확정 → 납기 확정 → 생산 확정."""

import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import SalesOrder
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


def test_order_confirm_and_tasks(client: TestClient, db: Session) -> None:  # noqa: F811
    """발주서 확정 (12/31 흐름 개편 4-1): 단계 표시줄 대신 확정 카드 → 확정하면 납기가 바로
    정해지고 할 일 카드(디자인 의뢰·목형 의뢰·원지·원단 발주·생산 오더)."""
    assert seed_sales_demo(db)
    ready_specs(db)  # 박스 인쇄 사양·칼사이즈, 속지 칼사이즈 확정 (12/18)
    o = db.scalar(select(SalesOrder))
    assert o is not None and o.status == "draft"
    page = ok(client, f"/sales/orders/{o.id}")
    assert "발주서 단계" not in page and "발주서 확정 →" in page and "생산 오더" in page
    assert "[발주서 확정]" in ok(client, "/sales/orders")

    r = client.post(f"/sales/orders/{o.id}/confirm", follow_redirects=False)
    assert r.status_code == 303 and o.status == "confirmed"
    tops = [ln for ln in o.lines if ln.parent_line_id is None]
    assert all(ln.due_confirmed_at is not None for ln in tops)  # 납기 최종 확정 단계 없음
    page = ok(client, f"/sales/orders/{o.id}")
    assert "order-tasks" in page and "생산관리 확인 대기" in page and "/due-confirm" not in page
    jobs = ok(client, f"/sales/orders/{o.id}?tab=jobs")
    assert "발주서 단계" not in jobs and "order-tasks" not in jobs


def test_order_views_and_one_save(client: TestClient, db: Session) -> None:  # noqa: F811
    """발주서 품목 탭 (12/26 견적처럼): 단계 탭 하나 + 줄 칸·준비비·기본 정보를 [저장] 한 번."""
    from app.domain.sales import prep

    assert seed_sales_demo(db)
    o = db.scalar(select(SalesOrder))
    assert o is not None and o.status == "draft"
    page = ok(client, f"/sales/orders/{o.id}")
    assert "발주서 확정 →" in page and 'id="o-save"' in page and "더 보기" in page
    assert "q-stack" not in page and "q-split" not in page and "좌우 2단" not in page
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
            "note": "한 번 저장",
        },
        headers=hx,
    )
    assert r.status_code == 200, r.text[:300]
    db.expire_all()
    assert ln.qty == 2000 and ln.unit_price == 1234 and str(ln.due_date) == "2027-02-01"
    assert ln.split_delivery
    assert prep.fees(ln) == {"design": 300000, "sample": 30000}
    assert o.note == "한 번 저장"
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
