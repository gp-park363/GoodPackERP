"""Job 생성·준비 작업 (설계서 7.3 끝·7.4·10.1, 13.3 ⑥).

수주 확정 → (sales.confirm_order가 ORDER_CONFIRMED_HOOKS 호출) → create_jobs:
    Job·Job 상세·확정 라우팅·준비 작업 생성 → MRP 소요량·발주서 초안 → 편성 가능일 계산.
이 모듈을 import하면 훅이 등록된다 (app.core.models가 import한다).
"""

from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit, clock, numbering
from app.core.errors import BusinessError
from app.domain.masterdata.models import RoutingLine
from app.domain.material import service as material
from app.domain.mes import service as mes
from app.domain.production import planning
from app.domain.production.models import Job, JobItem, JobRouting, PrepTask
from app.domain.sales import service as sales
from app.domain.sales.models import SalesOrder


def create_jobs(db: Session, order: SalesOrder, chk: sales.OrderCheck) -> list[Job]:
    jobs: list[Job] = []
    for jp in chk.jobs:
        dues = [it.line.due_date for it in jp.items if it.line.due_date]
        job = Job(
            code=numbering.next_number(db, "job", order_no=order.code),
            order_id=order.id,
            layout_id=jp.layout.id,
            status="preparing",
            input_sheets=jp.input_sheets,
            spare_sheets=jp.spare_sheets,
            plates=jp.plates,
            yield_rate=jp.yield_,
            due_date=min(dues) if dues else order.due_date,
        )
        db.add(job)
        db.flush()
        for it in jp.items:
            job.items.append(
                JobItem(
                    order_line_id=it.line.id,
                    item_id=it.line.item_id,
                    demand_kind=it.line.demand_kind,
                    design_id=it.line.design_id,
                    up=it.plan.up,
                    required_qty=it.plan.required_qty,
                    expected_qty=it.plan.expected_qty,
                    overrun_qty=it.plan.overrun_qty,
                )
            )
            it.line.status = "preparing"
        # 확정 라우팅: Split 전 공통 구간 (같은 Job 품목은 같다는 것을 확정 검증 ④가 보장)
        for ln in db.scalars(
            select(RoutingLine)
            .where(RoutingLine.item_id == jp.items[0].line.item_id)
            .order_by(RoutingLine.seq)
        ):
            if ln.process.after_split:
                continue
            job.routing.append(
                JobRouting(
                    seq=ln.seq,
                    process_code=ln.process_code,
                    process_detail_id=ln.process_detail_id,
                    is_outsourced=ln.is_outsourced,
                    partner_id=ln.partner_id,
                )
            )
        db.flush()
        planning.create_work_orders(db, job)  # 작업지시 (M4, 일정 없음)
        mes.create_outsource_orders(db, job)  # 외주 줄마다 외주 발주 초안 (M5)
        for code, why in jp.prep:
            job.prep_tasks.append(
                PrepTask(
                    code=numbering.next_number(db, "prep_task", job_no=job.code, task_code=code),
                    task_code=code,
                    reason=why,
                    status="open",
                )
            )
        db.flush()
        audit.record(
            db,
            "create",
            "job",
            job.id,
            summary=f"{job.code} 투입 {job.input_sheets}매, 준비 작업 {len(job.prep_tasks)}건",
        )
        jobs.append(job)
    material.plan_materials(db, order, jobs)
    for job in jobs:
        material.refresh_job_dates(db, job)
    return jobs


def set_prep_status(db: Session, task: PrepTask, status: str, note: str | None = None) -> None:
    if status not in ("open", "working", "done", "skipped"):
        raise BusinessError("알 수 없는 상태예요.")
    if status == "skipped" and not note:
        raise BusinessError("생략 사유를 넣어 주세요 (예: 기존 판배열 재사용).")
    task.status = status
    task.note = note or task.note
    task.done_at = clock.now() if status in ("done", "skipped") else None
    job = db.get(Job, task.job_id)
    assert job is not None
    material.refresh_job_dates(db, job)
    audit.record(db, status, "prep_task", task.id, summary=f"{task.code} {note or ''}".strip())


def order_jobs(db: Session, order_id: int) -> list[Job]:
    return list(db.scalars(select(Job).where(Job.order_id == order_id).order_by(Job.code)).unique())


def job_flags(db: Session, order: SalesOrder, today: date | None = None) -> list[str]:
    """수주 목록 '납기 위험': Job 예상 완료일이 납기를 넘거나, 자재 확약이 없어 계산이 안 됨."""
    if order.status != "confirmed":
        return []
    for job in order_jobs(db, order.id):
        if job.expected_done and job.due_date and job.expected_done > job.due_date:
            return ["risk"]
    return []


def late_jobs(db: Session, limit: int = 50) -> list[Job]:
    """예상 완료일이 납기를 넘는 진행 중 Job (납기 위험, 14.4)."""
    return list(
        db.scalars(
            select(Job)
            .where(
                Job.status.notin_(("split", "closed")),
                Job.expected_done.is_not(None),
                Job.due_date.is_not(None),
                Job.expected_done > Job.due_date,
            )
            .order_by(Job.due_date)
            .limit(limit)
        ).unique()
    )


# ---------------------------------------------------------------- 훅 등록 (한 번만)
if create_jobs not in sales.ORDER_CONFIRMED_HOOKS:
    sales.ORDER_CONFIRMED_HOOKS.append(create_jobs)  # type: ignore[arg-type]
if job_flags not in sales.ORDER_FLAG_CHECKS:
    sales.ORDER_FLAG_CHECKS.append(job_flags)
if planning.on_line_hold not in sales.LINE_HOLD_HOOKS:
    sales.LINE_HOLD_HOOKS.append(planning.on_line_hold)
if planning.notify_material_change not in material.SCHEDULE_CHANGE_HOOKS:
    material.SCHEDULE_CHANGE_HOOKS.append(planning.notify_material_change)
