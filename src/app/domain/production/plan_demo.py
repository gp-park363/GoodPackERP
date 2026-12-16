"""M4 데모 데이터: 인쇄기 2대, 작업지시, 판배열 완료 → 내일 주간 인쇄 작업계획·확정 → 소부 목록.

M3 데모 다음에 넣는다. 데모 수주 Job에 인쇄 계획이 있으면 인쇄기·작업지시만 맞추고 끝낸다.
데모 수주의 Job만 편성한다 (직접 넣은 Job은 건드리지 않는다, 12/16).
"""

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock
from app.domain.masterdata.models import Equipment
from app.domain.production import planning
from app.domain.production import service as prod
from app.domain.production.models import Job, WorkOrder, WorkPlan
from app.domain.sales.demo import DEMO_PO
from app.domain.sales.models import SalesOrder

PRINTERS = (
    ("P01", "1호기 하이델베르크 4색", 4, 6000),
    ("P02", "2호기 고모리 5색", 5, 5000),
)


def seed_equipment_demo(db: Session) -> list[str]:
    """인쇄기 2대 (설비 기준정보). 이미 있으면 건너뛴다."""
    log: list[str] = []
    for code, name, colors, sph in PRINTERS:
        if not db.scalar(select(Equipment.id).where(Equipment.code == code)):
            db.add(
                Equipment(
                    code=code,
                    name=name,
                    process_code="OP01",
                    max_sheet_length=800,
                    max_sheet_width=1100,
                    max_colors=colors,
                    sheets_per_hour=sph,
                )
            )
            log.append(f"인쇄기 {code} {name}")
    db.flush()
    return log


def seed_planning_demo(db: Session) -> list[str]:
    log = seed_equipment_demo(db)
    n = planning.ensure_work_orders(db)
    if n:
        log.append(f"작업지시 생성: Job {n}개 (M4 이전 Job)")
    job = db.scalar(
        select(Job)
        .join(SalesOrder, SalesOrder.id == Job.order_id)
        .where(
            SalesOrder.customer_po == DEMO_PO,
            Job.status.notin_(("split", "closed", "hold", "cancelled")),
        )
        .order_by(Job.id)
    )
    if job is None or db.scalar(
        select(WorkPlan.id)
        .join(WorkOrder, WorkOrder.id == WorkPlan.work_order_id)
        .where(WorkOrder.job_id == job.id)
        .limit(1)
    ):
        return log
    if planning.design_gate(job):  # 디자인 컨펌 전 Job은 판배열 못 함
        return log
    for t in job.prep_tasks:
        if t.task_code == "PP02" and t.status not in ("done", "skipped"):
            prod.set_prep_status(db, t, "done", "데모: 판배열 완료")
            log.append(f"판배열 완료 {t.code}")
    printing = planning.wo_of(job, planning.PRINT)
    p01 = db.scalar(select(Equipment).where(Equipment.code == "P01"))
    if printing is None or p01 is None:
        return log
    tomorrow = clock.today() + timedelta(days=1)
    warnings = planning.set_plan(db, printing, (tomorrow, planning.DAY), p01.id)
    plan = db.scalar(select(WorkPlan).where(WorkPlan.work_order_id == printing.id))
    if plan is not None and not planning.plan_blocked(db, printing):  # 이 Job 계획만 확정
        plan.status, plan.confirmed_at = "confirmed", clock.now()
    log.append(
        f"인쇄 작업계획 {printing.code} → 내일 주간 P01 1번"
        + (", 확정" if plan is not None and plan.status == "confirmed" else "")
        + (f" (경고: {', '.join(warnings)})" if warnings else "")
    )
    return log
