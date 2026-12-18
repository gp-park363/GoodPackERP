"""생산 확정 뒤 변경 요청·승인 (12/18 프로세스 잠금).

영업이 생산 확정한 라인의 수량·취소, 생산 중인 품목의 공정 추가·변경·삭제를 요청하면
생산관리 중 권한자(추가 역할 production_change)가 승인할 때 반영된다.
"""

import json
from decimal import Decimal as D
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core.auth.service import create_user
from app.core.errors import BusinessError
from app.core.notify import Notification
from app.domain.masterdata import service as md
from app.domain.masterdata.models import ProcessDetail, RoutingLine
from app.domain.production import changes
from app.domain.production.models import ChangeRequest
from app.domain.sales import service as sales
from app.domain.sales.demo import seed_sales_demo
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처
from tests.service.test_release import BOX, _line, _order, _released, demo  # noqa: F401

pytestmark = pytest.mark.db


def _toast(r: Any) -> str:
    return json.loads(r.headers.get("HX-Trigger", "{}")).get("toast", {}).get("message", "")


def test_order_line_requests_via_screen(client: TestClient, db: Session) -> None:  # noqa: F811
    assert seed_sales_demo(db)
    demo = db  # noqa: F811
    approver = create_user(
        demo, "chg-appr", "변경 승인", "test-password-1", roles=("planning", "production_change")
    )
    planner = create_user(demo, "chg-plan", "생산관리", "test-password-1", roles=("planning",))
    o, _job = _released(demo)
    box = _line(o, BOX)
    old = box.qty

    # 수량 칸을 바꿔 저장 → 바로 바뀌지 않고 요청
    r = client.post(
        f"/sales/orders/{o.id}/lines/{box.id}",
        data={"qty": str(old + 500), "change_reason": "고객 추가 주문"},
    )
    assert r.status_code == 200 and "생산관리에 요청" in _toast(r)
    assert box.qty == old and "승인 대기" in r.text and "고객 추가 주문" in r.text
    (cr,) = changes.pending(demo, order_id=o.id)
    assert cr.kind == "qty" and cr.reason == "고객 추가 주문"
    # 알림: 추가 역할을 가진 사람만 (생산관리 역할만으로는 아님)
    to = set(
        demo.scalars(
            select(Notification.recipient_user_id).where(
                Notification.kind == "production.change_request"
            )
        )
    )
    assert approver.id in to and planner.id not in to

    page = ok(client, "/production/changes")
    assert cr.summary in page and "/approve" in page
    r = client.post(f"/production/changes/{cr.id}/approve", follow_redirects=False)
    assert r.status_code == 303 and box.qty == old + 500 and cr.status == "approved"

    # 취소 요청 → 반려는 사유 필요 → 철회
    r = client.post(f"/sales/orders/{o.id}/lines/{box.id}/cancel", data={"reason": "고객 취소"})
    assert "라인 취소를 생산관리에 요청" in _toast(r) and box.status != "cancelled"
    (cr2,) = changes.pending(demo, order_id=o.id)
    assert client.post(f"/production/changes/{cr2.id}/reject").status_code >= 400
    client.post(f"/sales/orders/{o.id}/changes/{cr2.id}/withdraw")
    assert cr2.status == "withdrawn" and box.status != "cancelled"


def test_routing_requests_while_in_production(client: TestClient, db: Session) -> None:  # noqa: F811
    assert seed_sales_demo(db)
    demo = db  # noqa: F811
    o, _job = _released(demo)
    box = _line(o, BOX).item
    assert changes.routing_locked(demo, box.id)
    lines = md.routing_lines(demo, box.id)
    n = len(lines)
    page = ok(client, f"/masterdata/items/{box.id}?tab=routing")
    assert "생산 중인 품목이에요" in page

    # 추가·삭제 → 요청만, 공정은 그대로
    detail = demo.scalar(select(ProcessDetail).where(ProcessDetail.process_code == "OP03"))
    assert detail is not None
    r = client.post(
        f"/masterdata/items/{box.id}/routing",
        data={"seq": "95", "process_code": "OP03", "process_detail_id": detail.code},
    )
    assert "승인을 요청" in _toast(r), r.text.split("notice-error")[-1][:400]
    assert len(md.routing_lines(demo, box.id)) == n
    r = client.post(f"/masterdata/items/{box.id}/routing/{lines[-1].id}/delete")
    assert "승인을 요청" in _toast(r) and len(md.routing_lines(demo, box.id)) == n
    # 한꺼번에 바꾸기는 막는다
    r = client.post(f"/masterdata/items/{box.id}/routing/generate", data={"replace": "true"})
    assert r.status_code >= 400
    with pytest.raises(BusinessError, match="승인 대기"):
        changes.request_routing_delete(demo, lines[-1])

    (add,) = [c for c in changes.pending(demo, item_id=box.id) if c.kind == "routing_add"]
    (cr,) = [c for c in changes.pending(demo, item_id=box.id) if c.kind == "routing_delete"]
    assert "공정 삭제" in ok(client, f"/masterdata/items/{box.id}?tab=routing")
    changes.approve(demo, cr)
    assert len(md.routing_lines(demo, box.id)) == n - 1
    changes.approve(demo, add)  # 저장해 둔 값(세부 공정 등)으로 추가
    assert any(
        ln.seq == 95 and ln.process_detail_id == detail.id for ln in md.routing_lines(demo, box.id)
    )
    assert demo.get(RoutingLine, lines[-1].id) is None

    # 생산이 끝나면 (라인 취소) 잠금 없음
    for ln in o.lines:
        if ln.demand_kind == "order":
            sales.cancel_order_line(demo, o, ln, approved=True)
    assert not changes.routing_locked(demo, box.id)


def test_qty_request_rules(demo: Session) -> None:  # noqa: F811
    o = _order(demo)
    box = _line(o, BOX)
    with pytest.raises(BusinessError, match="생산 확정한 라인만"):
        changes.request_qty(demo, o, box, D(10))
    o, _job = _released(demo)
    box = _line(o, BOX)
    with pytest.raises(BusinessError, match="같아요"):
        changes.request_qty(demo, o, box, box.qty)
    with pytest.raises(BusinessError, match="0보다"):
        changes.request_qty(demo, o, box, D(0))
    assert demo.scalar(select(ChangeRequest.id)) is None


def test_due_change_after_release(client: TestClient, db: Session) -> None:  # noqa: F811
    """생산 확정 뒤 납기 변경 (12/18): 요청 → 생산관리 승인 때 라인·구성품·Job 납기 반영."""
    from datetime import timedelta

    from app.domain.production.models import Job

    assert seed_sales_demo(db)
    demo = db  # noqa: F811
    o, job = _released(demo)
    box = _line(o, BOX)
    old = box.due_date
    assert old is not None
    new = old + timedelta(days=7)
    with pytest.raises(BusinessError, match="납기 변경은 생산관리 승인"):
        sales.update_order_line(demo, o, box, {"due_date": new})
    r = client.post(
        f"/sales/orders/{o.id}/lines/{box.id}",
        data={"qty": str(box.qty), "due_date": new.isoformat(), "change_reason": "고객 요청"},
    )
    assert "납기 변경을 생산관리에 요청" in _toast(r) and box.due_date == old
    (cr,) = changes.pending(demo, order_id=o.id)
    assert cr.kind == "due" and f"→ {new}" in cr.summary
    # 같은 라인이어도 종류가 다르면 같이 요청할 수 있다
    changes.request_qty(demo, o, box, box.qty + 1)
    changes.approve(demo, cr)
    assert box.due_date == new
    assert all(c.due_date == new for c in o.lines if c.parent_line_id == box.id)
    demo.refresh(job)
    dues = [ji.order_line.due_date for ji in job.items if ji.order_line.due_date]
    assert job.due_date == min(dues)
    assert isinstance(job, Job)
