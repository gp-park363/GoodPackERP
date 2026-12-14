"""v1.4 6단계: 조건부 수주 확정 (3.6), 디자인 관문 (3.9), 컨펌 기한 경고.

관문: 판배열(PP02)·소부 시작·인쇄 편성 확정·외주 소부/인쇄 발주는 디자인 컨펌 뒤.
"""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core import clock, setting
from app.core.auth.service import create_user
from app.core.errors import BusinessError
from app.core.notify import Notification
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Equipment
from app.domain.production import planning
from app.domain.production import service as prod
from app.domain.production.models import Job
from app.domain.sales import service as sales
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Design, SalesOrder
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db


@pytest.fixture
def demo(db: Session) -> Session:
    """등록 상태 수주: 박스 디자인은 컨펌, 속지(I001050005100) 디자인은 시안 발송 상태."""
    assert seed_demo(db)
    assert seed_sales_demo(db)
    return db


def _order(db: Session) -> SalesOrder:
    o = db.scalar(select(SalesOrder))
    assert o is not None and o.status == "draft"
    return o


def _insert_design(db: Session) -> Design:
    d = db.scalar(select(Design).where(Design.code == "I001050005100-D01-00"))
    assert d is not None
    return d


def _printer(db: Session) -> Equipment:
    eq = Equipment(
        code="P01",
        name="1호기",
        process_code="OP01",
        max_sheet_length=800,
        max_sheet_width=1100,
        max_colors=4,
        sheets_per_hour=6000,
    )
    db.add(eq)
    db.flush()
    return eq


def _conditional(db: Session) -> tuple[SalesOrder, Job]:
    o = _order(db)
    due = clock.today() + timedelta(days=5)
    sales.confirm_order(
        db, o, can_conditional=True, conditional_reason="고객 급행 요청", design_due=due
    )
    job = db.scalar(select(Job).where(Job.order_id == o.id))
    assert job is not None
    return o, job


def test_check_conditional_only_for_permitted(demo: Session) -> None:
    o = _order(demo)
    plain = sales.check_order(demo, o)
    assert any("컨펌 완료가 아니에요" in e for e in plain.errors) and not plain.design_pending
    lead = sales.check_order(demo, o, can_conditional=True)
    assert lead.ok and any("I001050005100" in w for w in lead.design_pending)
    with pytest.raises(BusinessError, match="확정할 수 없어요"):
        sales.confirm_order(demo, o)  # 권한 없으면 지금처럼 오류
    # 설정에서 조건부 확정을 끄면 권한자도 오류
    setting.set_value(demo, setting.CONDITIONAL_CONFIRM, False)
    assert not sales.check_order(demo, o, can_conditional=True).ok


def test_conditional_needs_reason_and_due(demo: Session) -> None:
    o = _order(demo)
    with pytest.raises(BusinessError, match="사유와 컨펌 기한"):
        sales.confirm_order(demo, o, can_conditional=True, conditional_reason="급행")
    with pytest.raises(BusinessError, match="사유와 컨펌 기한"):
        sales.confirm_order(
            demo, o, can_conditional=True, design_due=clock.today() + timedelta(days=3)
        )
    with pytest.raises(BusinessError, match="오늘 이후"):
        sales.confirm_order(
            demo,
            o,
            can_conditional=True,
            conditional_reason="급행",
            design_due=clock.today() - timedelta(days=1),
        )
    o, job = _conditional(demo)
    assert o.status == "confirmed" and o.conditional_reason == "고객 급행 요청"
    assert o.design_due == clock.today() + timedelta(days=5)
    assert planning.design_pending(job) == ["I001050005100"]
    assert "design" in sales.order_flags(demo, o)


def test_design_gates_until_confirmed(demo: Session) -> None:
    """조건부 확정 Job: 판배열·소부·편성 확정은 컨펌 뒤, 가편성은 된다."""
    _, job = _conditional(demo)
    pp02 = next(t for t in job.prep_tasks if t.task_code == "PP02")
    with pytest.raises(BusinessError, match="디자인 컨펌 대기"):
        prod.set_prep_status(demo, pp02, "done", "판배열")
    plate = planning.wo_of(job, planning.PLATE)
    printing = planning.wo_of(job, planning.PRINT)
    assert plate is not None and printing is not None
    assert any("디자인 컨펌 대기" in u for u in planning.start_conditions(demo, plate))
    p01 = _printer(demo)
    assert p01 is not None
    warn = planning.place(demo, printing, p01.id, clock.today())  # 가편성
    assert any("가편성" in w for w in warn)
    n, skipped = planning.confirm(demo)
    assert n == 0 and any("디자인 컨펌 대기" in s for s in skipped)

    d = _insert_design(demo)
    sales.reply_proof(demo, d, "confirmed", replied_by="김담당")
    assert planning.design_gate(job) is None
    prod.set_prep_status(demo, pp02, "done", "판배열")
    assert not any("디자인" in u for u in planning.start_conditions(demo, plate))


def test_design_due_deadline_and_alert(demo: Session) -> None:
    """컨펌 기한 = min(조건부 확정 기한, 인쇄 시작 − 소부 리드타임 − 판배열 리드타임)."""
    planner = create_user(demo, "plan-t", "생산관리", "test-password-1", roles=("planning",))
    o, job = _conditional(demo)
    (row,) = planning.design_due_list(demo)
    assert row.job is job and row.plan_due is None and row.deadline == o.design_due
    printing = planning.wo_of(job, planning.PRINT)
    p01 = _printer(demo)
    assert printing is not None and p01 is not None
    day = clock.today() + timedelta(days=2)
    planning.place(demo, printing, p01.id, day)
    (row,) = planning.design_due_list(demo)
    assert row.plan_due == day - timedelta(days=1)  # 08:00 − 2시간 − 1일 → 전날
    assert row.deadline == row.plan_due

    assert planning.design_late(demo) == [] and planning.notify_design_due(demo) == 0
    late_day = day
    assert "design_late" in prod.job_flags(demo, o, late_day)
    assert planning.notify_design_due(demo, late_day) == 1
    notes = demo.scalars(select(Notification).where(Notification.kind == "order.design_due"))
    mine = [n for n in notes if n.recipient_user_id == planner.id]
    assert mine and all(job.code in n.title for n in mine)  # ERP 알림 + 바로채널

    sales.reply_proof(demo, _insert_design(demo), "confirmed", replied_by="김담당")
    assert planning.design_due_list(demo) == []


def test_web_conditional_confirm(client: TestClient, db: Session) -> None:  # noqa: F811
    assert seed_sales_demo(db)
    o = _order(db)
    check = ok(client, f"/sales/orders/{o.id}?tab=check")
    assert "조건부 확정할 때 사유와 컨펌 기한" in check
    assert "조건부 확정</button>" in ok(client, f"/sales/orders/{o.id}")
    due = clock.today() + timedelta(days=4)
    r = client.post(
        f"/sales/orders/{o.id}/confirm",
        data={"conditional_reason": "고객 급행", "design_due": due.isoformat()},
        follow_redirects=False,
    )
    assert r.status_code == 303 and o.status == "confirmed" and o.design_due == due
    page = ok(client, f"/sales/orders/{o.id}")
    assert "조건부 확정 · 컨펌 기한" in page and "디자인 미확정" in page
