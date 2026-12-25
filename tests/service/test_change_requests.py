"""생산 확정 뒤 변경 요청·승인 (12/18 프로세스 잠금).

영업이 생산 확정한 라인의 수량·납기·취소를 요청하면 생산리더가 승인할 때 반영된다.
생산 확정된 품목의 공정은 영업이 고치지 않는다 (12/18 2차).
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
from app.domain.masterdata.models import ProcessDetail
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
        demo, "chg-appr", "변경 승인", "test-password-1", roles=("planning", "production_lead")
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

    page = ok(client, f"/board/change/{cr.id}")  # 게시판 변경 요청 글에서 승인 (12/25)
    assert cr.summary in page and 'value="approve"' in page
    r = client.post(f"/production/changes/{cr.id}/approve", follow_redirects=False)
    assert r.status_code == 303 and box.qty == old + 500 and cr.status == "approved"

    # 취소 요청 → 반려는 사유 필요 → 철회
    r = client.post(f"/sales/orders/{o.id}/lines/{box.id}/cancel", data={"reason": "고객 취소"})
    assert "라인 취소를 생산관리에 요청" in _toast(r) and box.status != "cancelled"
    (cr2,) = changes.pending(demo, order_id=o.id)
    assert client.post(f"/production/changes/{cr2.id}/reject").status_code >= 400
    client.post(f"/sales/orders/{o.id}/changes/{cr2.id}/withdraw")
    assert cr2.status == "withdrawn" and box.status != "cancelled"


def test_sales_cannot_touch_routing_in_production(client: TestClient, db: Session) -> None:  # noqa: F811
    """생산 확정된 품목의 공정은 영업이 고치지 않는다: 요청도 없다 (12/18 2차)."""
    assert seed_sales_demo(db)
    demo = db  # noqa: F811
    o, _job = _released(demo)
    box = _line(o, BOX).item
    assert changes.routing_locked(demo, box.id)
    lines = md.routing_lines(demo, box.id)
    n = len(lines)
    page = ok(client, f"/masterdata/items/{box.id}?tab=routing")
    assert "영업은 공정을 바꿀 수 없어요" in page
    assert f"/routing/{lines[-1].id}/delete" not in page

    detail = demo.scalar(select(ProcessDetail).where(ProcessDetail.process_code == "OP03"))
    assert detail is not None
    r = client.post(
        f"/masterdata/items/{box.id}/routing",
        data={"seq": "95", "process_code": "OP03", "process_detail_id": detail.code},
    )
    assert r.status_code == 422 and "생산 확정된 품목" in r.text
    r = client.post(f"/masterdata/items/{box.id}/routing/{lines[-1].id}/delete")
    assert r.status_code == 422
    r = client.post(f"/masterdata/items/{box.id}/routing/generate", data={"replace": "true"})
    assert r.status_code == 422
    assert len(md.routing_lines(demo, box.id)) == n
    assert changes.pending(demo, item_id=box.id) == []

    # 생산이 끝나면 (라인 취소) 다시 고친다
    for ln in o.lines:
        if ln.demand_kind == "order":
            sales.cancel_order_line(demo, o, ln, approved=True)
    assert not changes.routing_locked(demo, box.id)
    r = client.post(f"/masterdata/items/{box.id}/routing/{lines[-1].id}/delete")
    assert r.status_code == 200 and len(md.routing_lines(demo, box.id)) == n - 1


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


def test_component_change_needs_lead_approval(client: TestClient, db: Session) -> None:  # noqa: F811
    """생산 중 품목의 구성품 추가·변경·삭제 (12/18): 생산리더 승인, 영업리더 알림."""
    assert seed_sales_demo(db)
    demo = db  # noqa: F811
    lead = create_user(demo, "cmp-sl", "영업리더", "test-password-1", roles=("sales_lead",))
    o, _job = _released(demo)
    box = _line(o, BOX).item
    assert changes.routing_locked(demo, box.id)
    url = f"/masterdata/items/{box.id}"
    hx = {"HX-Request": "true", "HX-Target": "tab"}
    pad = md.create_item(demo, "A", {"name": "EVA 패드", "sub_category": "ST"})
    demo.flush()
    n = len(md.components(demo, box.id))

    page = ok(client, f"{url}?tab=components")
    assert "생산리더" in page and "추가 요청" in page

    # 추가: 사유 없으면 안 됨 → 사유 넣으면 요청, 바로 반영 안 됨
    add = {"child_item_id": pad.code, "qty": "1", "input_process_code": "OP08"}
    r = client.post(f"{url}/components", data=add, headers=hx)
    assert r.status_code >= 400 and len(md.components(demo, box.id)) == n
    r = client.post(f"{url}/components", data=add | {"change_reason": "고객 요청 패드"}, headers=hx)
    assert r.status_code == 200 and "생산리더에게 승인을 요청" in _toast(r)
    assert len(md.components(demo, box.id)) == n
    (cr,) = changes.pending(demo, item_id=box.id)
    assert cr.kind == "component_add" and pad.code in cr.summary
    told = set(
        demo.scalars(
            select(Notification.recipient_user_id).where(Notification.kind == "item.component_info")
        )
    )
    assert lead.id in told
    assert "고객 요청 패드" in ok(client, f"{url}?tab=components")

    # 생산리더 승인 → 반영, 영업리더에게 다시 알림
    r = client.post(f"/production/changes/{cr.id}/approve", follow_redirects=False)
    assert r.status_code == 303 and cr.status == "approved"
    comp = next(c for c in md.components(demo, box.id) if c.child_item_id == pad.id)
    assert any(
        "승인" in t
        for t in demo.scalars(
            select(Notification.title).where(
                Notification.kind == "item.component_info",
                Notification.recipient_user_id == lead.id,
            )
        )
    )

    # 변경 요청 → 반려: 그대로
    r = client.post(
        f"{url}/components/{comp.id}", data={"qty": "3", "change_reason": "2장"}, headers=hx
    )
    assert r.status_code == 200 and comp.qty == 1
    (cr2,) = changes.pending(demo, item_id=box.id)
    assert cr2.kind == "component_update"
    client.post(f"/production/changes/{cr2.id}/reject", data={"note": "이번 수주 뒤에"})
    assert cr2.status == "rejected" and comp.qty == 1

    # 삭제 요청 → 철회 → 다시 요청 → 승인
    client.post(f"{url}/components/{comp.id}/delete", data={"change_reason": "빼기"}, headers=hx)
    (cr3,) = changes.pending(demo, item_id=box.id)
    assert cr3.kind == "component_delete" and len(md.components(demo, box.id)) == n + 1
    client.post(f"{url}/components/changes/{cr3.id}/withdraw", headers=hx)
    assert cr3.status == "withdrawn"
    client.post(f"{url}/components/{comp.id}/delete", data={"change_reason": "빼기"}, headers=hx)
    (cr4,) = changes.pending(demo, item_id=box.id)
    client.post(f"/production/changes/{cr4.id}/approve", follow_redirects=False)
    assert len(md.components(demo, box.id)) == n


def test_die_is_managed_by_die_team(client: TestClient, db: Session) -> None:  # noqa: F811
    """목형은 Job에서 만들지 않는다 (12/18): 목형실 할 일로 남고, 톰슨 작업에 상태만 보인다."""
    from app.domain.masterdata.models import Asset
    from app.domain.production import tooling

    assert seed_sales_demo(db)
    demo = db  # noqa: F811
    # 알림 받을 목형실 (빈 DB에도 있게: 앞 테스트가 남긴 사용자에 기대지 않는다)
    create_user(demo, "die-room", "목형실", "test-password-1", roles=("design_die",))
    for a in demo.scalars(select(Asset).where(Asset.kind == "MD")):
        a.status = "disposed"  # 목형이 없는 상태로 생산 확정
    demo.flush()
    _o, job = _released(demo)
    task = next(t for t in job.prep_tasks if t.task_code == "PP03")
    info = tooling.die_info(demo, job)
    assert info is not None and info == ("목형 없음 · 목형실 할 일 (발주 전)", "orange")
    assert demo.scalar(select(Notification.id).where(Notification.kind == "die.todo").limit(1))

    page = ok(client, f"/production/jobs/{job.id}")
    assert info[0] in page and "목형은 목형실이 관리해요" in page
    assert f"/prep/{task.id}" not in page
    r = client.post(f"/production/jobs/{job.id}/prep/{task.id}", data={"status": "done"})
    assert r.status_code == 422 and task.status == "open"
    wo = next(w for w in job.work_orders if w.process_code == tooling.DIE_PROCESS)
    assert info[0] in ok(client, f"/mes/wo/{wo.id}")
    assert info[0] in ok(client, "/production/plan?process=OP05")
