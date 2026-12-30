"""M4: 작업지시 → 작업계획(근무조)·확정 → 기계 배정 → 소부 목록 Pull → 순서 변경 → 재소부.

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
from app.domain.masterdata.models import Equipment, Process
from app.domain.material import service as mat
from app.domain.material.models import PurchaseOrder
from app.domain.production import planning
from app.domain.production.demo import seed_production_demo
from app.domain.production.models import Job, JobRouting, WorkPlan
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
    plan = m4.scalar(select(WorkPlan))
    assert plan is not None and plan.status == "confirmed" and plan.seq == 1
    rows = planning.plate_list(m4)
    assert [r.wo.process_code for r in rows] == ["OP00"]
    lead = timedelta(minutes=120)
    assert rows[0].need_at == rows[0].print_start - lead
    assert (plan.plan_date, plan.shift) == (clock.today() + timedelta(days=1), "day")
    assert rows[0].print_start == planning.shift_start(m4, "OP01", plan.plan_date, "day")
    assert rows[0].print_start.strftime("%H:%M") == "09:00"
    assert rows[0].material == "waiting"  # 공급사 회신 전
    # 착수 조건: 소부는 확정 → 가능, 인쇄는 소부·자재 미완
    plate = planning.wo_of(job, "OP00")
    printing = planning.wo_of(job, "OP01")
    assert plate and printing
    assert planning.start_conditions(m4, plate) == []
    assert set(planning.start_conditions(m4, printing)) == {"소부(OP00) 미완료", "시트 자재 미입고"}


def test_reorder_moves_plate_list(m4: Session) -> None:
    """같은 인쇄기에 두 번째 Job을 앞 순번으로 넣으면 소부 목록 순서도 바뀐다 (11.5)."""
    job = _job(m4)
    plan = m4.scalar(select(WorkPlan))
    assert plan is not None
    # 두 번째 Job: 다른 고객 발주에 작업지시만 가진 Job을 직접 만든다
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
    planning.set_plan(m4, wo2, (plan.plan_date, plan.shift), plan.equipment_id)
    assert plan.seq == 1  # 새로 넣은 계획은 그 기계 맨 뒤
    n, skipped = planning.confirm(m4)
    assert n == 1 and not skipped
    new = m4.scalar(select(WorkPlan).where(WorkPlan.work_order_id == wo2.id))
    assert new is not None
    planning.move_plan(m4, new, -1)  # 공정 팀장이 앞으로
    assert (new.seq, plan.seq) == (1, 2)
    rows = planning.plate_list(m4)
    assert [r.job.code for r in rows] == ["SO-TEST-J01", job.code]
    # 앞 Job 예상 시간(전환 30분 + 6000매 ÷ 6000매/시 = 90분) 뒤에 시작
    assert rows[1].print_start - rows[0].print_start == timedelta(minutes=90)
    # 다른 인쇄기로 옮기면 원래 칸 순번이 다시 매겨진다
    planning.assign_equipment(m4, new, _eq(m4, "PR000002").id)
    assert plan.seq == 1


def test_blocked_job_cannot_be_planned(m4: Session) -> None:
    """판배열은 목형실이 확정한 판 구성 그대로 (12/17): 생산 PP02 없고 관문도 아니다."""
    job = _job(m4)
    assert "PP02" not in {t.task_code for t in job.prep_tasks}
    assert job.layout.status == "confirmed"
    printing = planning.wo_of(job, "OP01")
    assert printing is not None
    job.status, job.hold_reason = "hold", "고객 요청"
    with pytest.raises(BusinessError, match="Job 보류"):
        planning.set_plan(m4, printing, (clock.today(), "night"), _eq(m4, "PR000001").id)
    job.status, job.hold_reason = "preparing", None
    planning.set_plan(m4, printing, (clock.today(), "night"))
    job.status = "hold"
    n, skipped = planning.confirm(m4)
    assert n == 0 and "Job 보류" in skipped[0]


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
    """고객 발주 후 디자인 변경 → Job 보류·편성 해제·판 폐기, 재컨펌 → 다시 준비 중 (7.8, 11.5)."""
    job = _job(m4)
    plate = planning.wo_of(job, "OP00")
    assert plate is not None
    planning.set_plate_status(m4, plate, "working")
    planning.set_plate_status(m4, plate, "done")
    d = m4.scalar(select(Design).where(Design.code == "F001050002300-D01-00"))
    assert d is not None
    new = sales.new_design_version(m4, d, "뒷면 문구 변경")
    assert job.status == "hold"
    assert m4.scalar(select(WorkPlan)) is None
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
    cards = planning.plan_rows(m4, "OP01", today)
    assert any("확약일" in w for c in cards for w in c.warnings)


def test_slots_and_shift_times(m4: Session) -> None:
    """근무조는 오늘 야간 · 내일 주간만. 시작 = 공정 값, 없으면 기본 (주간 09:00 · 야간 20:00)."""
    today = clock.today()
    assert planning.slots(today) == [(today, "night"), (today + timedelta(days=1), "day")]
    assert planning.shift_start(m4, "OP03", today, "night").strftime("%H:%M") == "20:00"
    assert planning.shift_minutes(m4, "OP03") == 480
    proc = m4.get(Process, "OP03")
    assert proc is not None
    proc.night_start, proc.shift_hours = "19:30", 10
    assert planning.shift_start(m4, "OP03", today, "night").strftime("%H:%M") == "19:30"
    assert planning.shift_minutes(m4, "OP03") == 600
    job = _job(m4)
    printing = planning.wo_of(job, "OP01")
    assert printing is not None
    with pytest.raises(BusinessError, match="오늘 야간 또는 내일 주간"):
        planning.set_plan(m4, printing, (today + timedelta(days=2), "day"))
    plate = planning.wo_of(job, "OP00")
    assert plate is not None
    with pytest.raises(BusinessError, match="소부"):
        planning.set_plan(m4, plate, (today, "night"))
    assert "OP00" not in [p.code for p in planning.plan_processes(m4)]


def test_every_inhouse_process_planned(m4: Session) -> None:
    """인쇄 말고 다른 사내 공정도 근무조에 넣고, 바꾸면 다시 작성 상태 → 확정."""
    job, today = _job(m4), clock.today()
    wo = next(
        w for w in job.work_orders if w.process_code not in ("OP00", "OP01") and not w.is_outsourced
    )
    assert wo in planning.plannable(m4, wo.process_code)
    planning.set_plan(m4, wo, (today, "night"))
    plan = m4.scalar(select(WorkPlan).where(WorkPlan.work_order_id == wo.id))
    assert plan is not None and plan.equipment_id is None and plan.status == "planned"
    n, _ = planning.confirm(m4)
    assert n == 1 and plan.status == "confirmed"
    planning.set_plan(m4, wo, (today + timedelta(days=1), "day"))
    assert plan.status == "planned"  # 근무조를 바꾸면 다시 확정해야
    planning.set_plan(m4, wo, None)
    assert m4.scalar(select(WorkPlan).where(WorkPlan.work_order_id == wo.id)) is None


def test_lead_sees_confirmed_by_machine(m4: Session) -> None:
    """공정 팀장 화면: 확정 계획을 기계별로, 근무 시간을 넘으면 추가근무."""
    job, today = _job(m4), clock.today()
    views = planning.assign_view(m4, ["OP01"], today)
    assert [v.label for v in views] == ["오늘 야간", "내일 주간"]
    day = views[1]
    p01 = next(g for g in day.groups if g.equipment and g.equipment.code == "PR000001")
    assert [p.work_order.job_id for p, _, _ in p01.rows] == [job.id]
    _, at, mins = p01.rows[0]
    assert at is not None and at.strftime("%H:%M") == "09:00" and mins
    assert p01.overtime == 0
    p01.minutes = p01.limit + 30
    assert p01.overtime == 30
    other = planning.wo_of(job, "OP04")
    assert other is not None
    with pytest.raises(BusinessError, match="OP04 공정의 기계"):
        planning.set_plan(m4, other, (today, "night"), _eq(m4, "PR000001").id)


def test_sub_materials_do_not_block_plan(m4: Session) -> None:
    """부자재(판재)·부속품은 확약·재고 없이도 계획·확정 (12/16). 막는 건 원지·원단만."""
    from app.domain.material.models import PurchaseOrderLine, Requirement

    job, today = _job(m4), clock.today()
    reqs = list(m4.scalars(select(Requirement).where(Requirement.job_id == job.id)))
    assert {r.kind for r in reqs} >= {"sheet", "plate"}
    me = None
    for r in reqs:  # 원지·원단만 확약, 판재·부속품은 회신 대기 그대로
        line = m4.get(PurchaseOrderLine, r.po_line_id) if r.po_line_id else None
        if r.kind != "sheet" or line is None:
            continue
        po = m4.get(PurchaseOrder, line.po_id)
        assert po is not None
        if po.status == "draft":
            mat.send_po(m4, po)
        me = mat.Actor(user_id=None, partner_id=po.partner_id)
        mat.accept(m4, po, line, [(line.qty, today)], me)
    assert me is not None
    others = [r for r in reqs if r.kind != "sheet"]
    # 판재·부속품: 재고 없이 순소요가 남고 확약(발주 확약)도 없다
    assert others and all(r.net_qty > 0 and r.allocated_qty == 0 for r in others)
    assert not any(
        (ln := m4.get(PurchaseOrderLine, r.po_line_id)) and ln.status == "confirmed"
        for r in others
        if r.po_line_id
    )
    mat.refresh_job_dates(m4, job)
    assert job.ready_date is not None  # 판재·부속품 미확약이어도 편성 가능일이 나온다
    assert planning.material.sheet_status(m4, job, today)[0] == "confirmed"
    wo = planning.wo_of(job, "OP04")
    assert wo is not None
    warn = planning.set_plan(m4, wo, (today, "night"))
    assert not any("자재" in w for w in warn)
    n, skipped = planning.confirm(m4)
    assert n == 1 and not skipped
