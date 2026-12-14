"""M4: 작업지시 → 인쇄 계획 편성·확정 → 소부 목록 Pull → 순서 변경 → 재소부 → 디자인 변경.

통합 시나리오 11~14 (개발 계획 M4) 를 서비스 수준에서 확인한다.
"""

from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core import clock
from app.core.errors import BusinessError
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Equipment
from app.domain.material import service as mat
from app.domain.material.models import PurchaseOrder
from app.domain.production import planning
from app.domain.production import service as prod
from app.domain.production.demo import seed_production_demo
from app.domain.production.models import Job, JobRouting, PrintPlan
from app.domain.production.plan_demo import seed_planning_demo
from app.domain.sales import service as sales
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Design

pytestmark = pytest.mark.db


@pytest.fixture
def m4(db: Session) -> Session:
    assert seed_demo(db)
    assert seed_sales_demo(db)
    assert seed_production_demo(db)
    assert seed_planning_demo(db)
    return db


def _job(db: Session) -> Job:
    job = db.scalar(select(Job))
    assert job is not None
    return job


def _eq(db: Session, code: str) -> Equipment:
    eq = db.scalar(select(Equipment).where(Equipment.code == code))
    assert eq is not None
    return eq


def test_work_orders_follow_routing(m4: Session) -> None:
    job = _job(m4)
    codes = [w.code for w in job.work_orders]
    assert codes[0] == f"{job.code}-010" and len(codes) == len(job.routing)
    plate = planning.wo_of(job, "OP00")
    assert plate is not None and plate.planned_qty == job.plates and plate.unit_code == "PLATE"
    printing = planning.wo_of(job, "OP01")
    assert printing is not None and printing.planned_qty == job.input_sheets


def test_demo_plan_confirmed_and_plate_list(m4: Session) -> None:
    job = _job(m4)
    plan = m4.scalar(select(PrintPlan))
    assert plan is not None and plan.status == "confirmed" and plan.seq == 1
    rows = planning.plate_list(m4)
    assert [r.wo.process_code for r in rows] == ["OP00"]
    lead = timedelta(minutes=120)
    assert rows[0].need_at == rows[0].print_start - lead
    assert rows[0].print_start == planning.day_start(m4, plan.plan_date)
    assert rows[0].material == "waiting"  # 공급사 회신 전
    # 착수 조건: 소부는 판배열 완료 + 확정 → 가능, 인쇄는 소부·자재 미완
    plate = planning.wo_of(job, "OP00")
    printing = planning.wo_of(job, "OP01")
    assert plate and printing
    assert planning.start_conditions(m4, plate) == []
    assert set(planning.start_conditions(m4, printing)) == {"소부(OP00) 미완료", "시트 자재 미입고"}


def test_reorder_moves_plate_list(m4: Session) -> None:
    """같은 인쇄기에 두 번째 Job을 앞 순번으로 넣으면 소부 목록 순서도 바뀐다 (11.5)."""
    job = _job(m4)
    plan = m4.scalar(select(PrintPlan))
    assert plan is not None
    # 두 번째 Job: 다른 수주에 작업지시만 가진 Job을 직접 만든다
    o2 = sales.create_order(m4, {"customer_id": job.order.customer_id})
    other = Job(
        code="SO-TEST-J01",
        order_id=o2.id,
        layout_id=job.layout_id,
        status="preparing",
        input_sheets=6000,
        plates=4,
        yield_rate=job.yield_rate,
        due_date=job.due_date,
    )
    other.routing = []
    m4.add(other)
    m4.flush()
    for r in job.routing:
        other.routing.append(
            JobRouting(seq=r.seq, process_code=r.process_code, is_outsourced=r.is_outsourced)
        )
    m4.flush()
    planning.create_work_orders(m4, other)
    wo2 = planning.wo_of(other, "OP01")
    assert wo2 is not None
    planning.place(m4, wo2, plan.equipment_id, plan.plan_date, index=0)
    assert plan.seq == 2
    planning.confirm(m4)
    rows = planning.plate_list(m4)
    assert [r.job.code for r in rows] == ["SO-TEST-J01", job.code]
    # 앞 Job 예상 시간(전환 30분 + 6000매 ÷ 6000매/시 = 90분) 뒤에 시작
    assert rows[1].print_start - rows[0].print_start == timedelta(minutes=90)
    # 다른 인쇄기로 옮기면 원래 칸 순번이 다시 매겨진다
    planning.place(m4, wo2, _eq(m4, "P02").id, plan.plan_date)
    assert plan.seq == 1


def test_blocked_job_cannot_be_planned(m4: Session) -> None:
    job = _job(m4)
    printing = planning.wo_of(job, "OP01")
    assert printing is not None
    pp02 = next(t for t in job.prep_tasks if t.task_code == "PP02")
    prod.set_prep_status(m4, pp02, "open")
    with pytest.raises(BusinessError, match="판배열"):
        planning.place(m4, printing, _eq(m4, "P01").id, clock.today())


def test_plate_flow_and_remake(m4: Session) -> None:
    job = _job(m4)
    plate = planning.wo_of(job, "OP00")
    assert plate is not None
    planning.set_plate_status(m4, plate, "working")
    planning.set_plate_status(m4, plate, "done")
    assert planning.plate_list(m4) == []  # 완료된 소부는 목록에서 빠진다
    with pytest.raises(BusinessError, match="사유"):
        planning.set_plate_status(m4, plate, "remake")
    planning.set_plate_status(m4, plate, "remake", "인쇄 중 판 불량")
    rows = planning.plate_list(m4)
    assert rows and rows[0].wo.urgent  # 맨 위 긴급


def test_design_change_unplans_job(m4: Session) -> None:
    """수주 후 디자인 변경 → Job 보류·편성 해제·판 폐기, 재컨펌 → 다시 준비 중 (7.8, 11.5)."""
    job = _job(m4)
    plate = planning.wo_of(job, "OP00")
    assert plate is not None
    planning.set_plate_status(m4, plate, "working")
    planning.set_plate_status(m4, plate, "done")
    d = m4.scalar(select(Design).where(Design.code == "F001050002300-D01-00"))
    assert d is not None
    new = sales.new_design_version(m4, d, "뒷면 문구 변경")
    assert job.status == "hold"
    assert m4.scalar(select(PrintPlan)) is None
    assert plate.status == "waiting" and "판 폐기" in (plate.note or "")
    sales.send_proof(m4, new)
    sales.reply_proof(m4, new, "confirmed", replied_by="김담당")
    assert job.status == "preparing" and job.hold_reason is None


def test_material_change_flags_plan(m4: Session) -> None:
    """확약일이 편성일 뒤로 밀리면 영향받는 계획으로 잡힌다 (11.5)."""
    job, today = _job(m4), clock.today()
    po = m4.scalar(select(PurchaseOrder))
    assert po is not None
    me = mat.Actor(user_id=None, partner_id=po.partner_id)
    for ln in po.lines:
        mat.accept(m4, po, ln, [(ln.qty, today)], me)
    assert planning.plans_behind_material(m4, [job]) == []
    ln = po.lines[0]
    mat.change_schedule(m4, po, ln, ln.deliveries[0], today + timedelta(days=5), "지연", me)
    hit = planning.plans_behind_material(m4, [job])
    assert len(hit) == 1
    b = planning.board(m4, today, 3)
    cards = [c for cs in b.cells.values() for c in cs]
    assert any("확약일" in w for c in cards for w in c.warnings)
