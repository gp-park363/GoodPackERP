"""Job 생성·준비 작업 (설계서 7.3 끝·7.4·10.1, 13.3 ⑥).

생산 확정 → (sales.release가 ORDER_RELEASED_HOOKS 호출) → create_jobs:
    Job·Job 상세·확정 라우팅·준비 작업 생성 → MRP 소요량·발주서 초안 → 편성 가능일 계산.
이 모듈을 import하면 훅이 등록된다 (app.core.models가 import한다).
"""

from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit, clock, notify, numbering
from app.core.auth.service import users_with_permission
from app.core.context import current_actor
from app.core.errors import BusinessError
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Layout
from app.domain.material import preorder
from app.domain.material import service as material
from app.domain.mes import service as mes
from app.domain.production import die, lots, order_cancel, planning
from app.domain.production import permissions as perm
from app.domain.production.models import JOB_ENDED, Job, JobItem, JobRouting, PrepTask
from app.domain.sales import service as sales
from app.domain.sales.models import SalesOrder, SalesOrderLine


def create_jobs(
    db: Session, order: SalesOrder, chk: sales.OrderCheck, final: bool = True
) -> list[Job]:
    """생산 확정한 라인(chk.lines)의 Job. final = 발주서의 남은 생산 라인이 모두 확정됨."""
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
        # 확정 라우팅: Split 전 공통 구간 = 판의 공정 (같은 판은 같은 공정, 12/24 판 먼저 구조)
        for ln in md.plate_routing_lines(db, jp.layout.id):
            if ln.process.after_split:
                continue
            detail_id = ln.process_detail_id
            if ln.process_code == planning.PLATE:  # 소부 세부 공정 = 판 종류 (v1.4 3.6)
                pd = md.plate_detail(db, jp.plate_type)
                detail_id = pd.id if pd else detail_id
            job.routing.append(
                JobRouting(
                    seq=ln.seq,
                    process_code=ln.process_code,
                    process_detail_id=detail_id,
                    is_outsourced=ln.is_outsourced,
                    partner_id=ln.partner_id,
                )
            )
        db.flush()
        if lots.is_split_delivery(job):  # 분할 납품 (12/18): 생산관리 확인 뒤 인쇄·후공정 Lot
            lots.to_review(db, job)
        else:
            planning.create_work_orders(db, job)  # 작업지시 (M4, 일정 없음)
            mes.create_outsource_orders(db, job)  # 외주 줄마다 외주 발주 초안 (M5)
        for code, why in jp.prep:
            if code == die.DIE and die.link_to_job(db, job, why):
                continue  # 의뢰에서 발주한 목형 작업을 이어서 쓴다 (v1.4 3.8)
            job.prep_tasks.append(
                PrepTask(
                    code=numbering.next_number(db, "prep_task", job_no=job.code, task_code=code),
                    task_code=code,
                    reason=why,
                    status="open",
                    dieline_id=job.layout.dieline_id if code == die.DIE else None,
                )
            )
            if code == die.DIE:
                _tell_die_team(db, job)
        db.flush()
        audit.record(
            db,
            "create",
            "job",
            job.id,
            summary=f"{job.code} 투입 {job.input_sheets}매, 준비 작업 {len(job.prep_tasks)}건",
        )
        jobs.append(job)
    # 선발주 맞춰 보기 (v1.4 3.10): 생산 확정 때. 남은 라인이 있으면 안 맞는 선발주는 남겨 둔다
    covered, msgs = preorder.reconcile(db, order, jobs, final=final)
    material.plan_materials(db, order, jobs, covered, lines=chk.lines)
    if msgs:
        _notify_buyers(db, order, msgs)
    for job in jobs:
        material.refresh_job_dates(db, job)
    return jobs


def _tell_die_team(db: Session, job: Job) -> None:
    """생산 확정됐는데 목형이 없다 → 목형실 할 일 (12/18: 목형은 목형실이 관리, Job에서 안 함)."""
    ids = users_with_permission(db, perm.DIE_ORDER, explicit=True)
    if ids:
        notify.notify(
            db,
            "die.todo",
            f"목형 할 일: {job.code} 판 구성 {job.layout.code} 목형 없음",
            body="생산 확정된 Job이에요. 목형 발주 화면에서 발주해 주세요 "
            "(톰슨 착수 조건, 입고는 생산관리).",
            link="/design/dies",
            entity="job",
            entity_id=job.id,
            user_ids=ids,
        )


def _notify_buyers(db: Session, order: SalesOrder, msgs: list[str]) -> None:
    # 선발주 = 원지·원단: 원지·원단 발주 담당(영업)과 전체 발주 권한자 (12/16)
    ids = sorted(
        set(users_with_permission(db, "purchase.sheet.order", explicit=True))
        | set(users_with_permission(db, "purchase.order.edit"))
    )
    if ids:
        notify.notify(
            db,
            "po.preorder_match",
            f"선발주 맞춰 보기 {order.code}",
            body="\n".join(msgs),
            link=f"/sales/orders/{order.id}?tab=preorder",
            entity="sales_order",
            entity_id=order.id,
            user_ids=ids,
        )


def set_prep_status(db: Session, task: PrepTask, status: str, note: str | None = None) -> None:
    if status not in ("open", "working", "done", "skipped"):
        raise BusinessError("알 수 없는 상태예요.")
    if status == "skipped" and not note:
        raise BusinessError("생략 사유를 넣어 주세요 (예: 기존 목형 재사용).")
    job = db.get(Job, task.job_id) if task.job_id else None
    if task.task_code == RESIN and status in ("working", "done") and task.status == "open":
        check_resin_duplicate(db, task, job)
    if status == "done" and task.task_code == die.DIE and task.layout_id and not task.asset_id:
        die.complete_die(db, task)  # 의뢰에서 발주한 목형: 완료 = 목형 자산 등록
        task.note = note or task.note
        return
    task.status = status
    task.note = note or task.note
    task.done_at = clock.now() if status in ("done", "skipped") else None
    if job is not None:
        material.refresh_job_dates(db, job)
    audit.record(db, status, "prep_task", task.id, summary=f"{task.code} {note or ''}".strip())


RESIN = "PP05"


def check_resin_duplicate(db: Session, task: PrepTask, job: Job | None) -> None:
    """수지판 발주 (변경 검토 2.9, 12/17 영업): 같은 판 구성에 이미 발주한 수지판이 있으면 막고,
    발주하면 다른 발주 권한자에게 알린다 (중복 발주 방지)."""
    layout_id = job.layout_id if job is not None else task.layout_id
    if layout_id is not None:
        other = db.scalar(
            select(PrepTask)
            .outerjoin(Job, Job.id == PrepTask.job_id)
            .where(
                PrepTask.task_code == RESIN,
                PrepTask.id != task.id,
                PrepTask.status.in_(("working", "done")),
                (Job.layout_id == layout_id) | (PrepTask.layout_id == layout_id),
            )
            .limit(1)
        )
        if other is not None:
            raise BusinessError(
                f"같은 판 구성의 수지판을 이미 발주했어요: {other.code}",
                "그 수지판을 쓰거나, 다시 만들어야 하면 그 작업을 먼저 정리해 주세요.",
            )
    me = current_actor().user_id
    users = [u for u in users_with_permission(db, perm.RESIN_ORDER) if u != me]
    if users:
        notify.notify(
            db,
            "prep",
            f"수지판 발주: {task.code}",
            body="수지판을 발주했어요. 중복 발주하지 않게 확인해 주세요.",
            link="/sales/tooling",
            entity="prep_task",
            entity_id=task.id,
            user_ids=users,
        )


def order_jobs(db: Session, order_id: int) -> list[Job]:
    return list(db.scalars(select(Job).where(Job.order_id == order_id).order_by(Job.code)).unique())


def job_flags(db: Session, order: SalesOrder, today: date | None = None) -> list[str]:
    """발주서 목록 '납기 위험': Job 예상 완료일이 납기를
    넘거나, 자재 확약이 없어 계산이 안 됨."""
    if order.status != "confirmed":
        return []
    out: list[str] = []
    jobs = order_jobs(db, order.id)
    if any(j.expected_done and j.due_date and j.expected_done > j.due_date for j in jobs):
        out.append("risk")
    if planning.design_late(db, today, jobs):
        out.append("design_late")  # 조건부 확정 컨펌 기한 지남 (v1.4 3.6)
    return out


def late_jobs(db: Session, limit: int = 50) -> list[Job]:
    """예상 완료일이 납기를 넘는 진행 중 Job (납기 위험, 14.4)."""
    return list(
        db.scalars(
            select(Job)
            .where(
                Job.status.notin_(JOB_ENDED),
                Job.expected_done.is_not(None),
                Job.due_date.is_not(None),
                Job.expected_done > Job.due_date,
            )
            .order_by(Job.due_date)
            .limit(limit)
        ).unique()
    )


# ---------------------------------------------------------------- 훅 등록 (한 번만)
def on_lines_cancelled(db: Session, lines: list[SalesOrderLine], reason: str | None) -> list[str]:
    """발주서·라인 취소 (7.8). Job의 라인이 모두 취소되면 Job 취소 → 편성 해제·판 폐기·외주 취소.

    일부만 취소면 Job은 그대로 두고 경고만 (투입 시트 재계산은 시나리오 19).
    """
    ids = [ln.id for ln in lines]
    out: list[str] = []
    for job in db.scalars(
        select(Job).join(JobItem, JobItem.job_id == Job.id).where(JobItem.order_line_id.in_(ids))
    ).unique():
        if job.status in ("cancelled", "closed"):
            continue  # closed = 분할 납품 모 Job (인쇄 끝, Lot이 따로 처리된다)
        whole = all(ji.order_line.status == "cancelled" for ji in job.items)
        if job.status == "split":
            if whole:  # Split 뒤 (12/18): 포장 전 작업 중단·외주 취소, 만든 수량은 재고
                out += order_cancel.stop_split_job(db, job, reason)
            else:
                out.append(f"{job.code}은(는) 이미 Split했어요. 만든 수량은 재고로 남아요.")
            continue
        if not whole:
            out.append(f"{job.code}: 일부 라인만 취소돼 Job은 그대로예요. 투입 시트를 확인하세요.")
            continue
        out += planning.cancel_job(db, job, reason)
        out += mes.cancel_outsourcing(db, job)
        out += material.notify_job_cancelled(db, job)
        out += order_cancel.close_prep(db, job, reason)
    return out


def on_plate_type(
    db: Session, order: SalesOrder, lines: list[SalesOrderLine], plate_type: str
) -> list[str]:
    """확정 뒤 판 종류 변경 (v1.4 3.6): 소부 시작 전이면 작업지시 세부 공정과 판재 소요를 바꾼다."""
    ids = {ln.id for ln in lines}
    pd = md.plate_detail(db, plate_type)
    if pd is None:
        raise BusinessError(
            f"소부 세부 공정 {plate_type}이(가) 없어요.", "기준정보에서 추가해 주세요."
        )
    out: list[str] = []
    for job in db.scalars(
        select(Job).join(JobItem, JobItem.job_id == Job.id).where(JobItem.order_line_id.in_(ids))
    ).unique():
        if job.status in JOB_ENDED:
            continue
        wo = material.plate_wo(job)
        if wo is None:
            continue
        if wo.status != "waiting" or wo.started_at is not None:
            raise BusinessError(
                f"{job.code} 소부를 이미 시작해서 판 종류를 바꿀 수 없어요.",
                "판을 다시 만들어야 하면 생산관리와 상의해 주세요.",
            )
        wo.detail, wo.film_done_at = pd, None
        for r in job.routing:
            if r.process_code == planning.PLATE:
                r.detail = pd
        db.flush()
        out += material.replan_plates(db, job)
        audit.record(db, "plate_type", "job", job.id, summary=f"{job.code} 판 → {plate_type}")
    return out


def _plate_has_job(db: Session, lay: Layout, quote_id: int | None) -> bool:
    """판을 쓰는 Job이 있는지 (판 먼저 구조 12/24: 기준 판을 함부로 중지하지 않게)."""
    return bool(db.scalar(select(Job.id).where(Job.layout_id == lay.id).limit(1)))


if _plate_has_job not in md.PLATE_USED_CHECKS:
    md.PLATE_USED_CHECKS.append(_plate_has_job)
if material.component_stock not in sales.COMPONENT_STOCK_CHECKS:
    sales.COMPONENT_STOCK_CHECKS.append(material.component_stock)
if create_jobs not in sales.ORDER_RELEASED_HOOKS:
    sales.ORDER_RELEASED_HOOKS.append(create_jobs)
if order_cancel.impact not in sales.CANCEL_IMPACT_HOOKS:
    sales.CANCEL_IMPACT_HOOKS.append(order_cancel.impact)
if order_cancel.on_order_cancelled not in sales.ORDER_CANCEL_HOOKS:
    sales.ORDER_CANCEL_HOOKS.append(order_cancel.on_order_cancelled)
# 선발주 (12/23): 취소 영향에 보이고, 취소하면 쓸 Job 없는 선발주를 정리
if preorder.cancel_impact not in sales.CANCEL_IMPACT_HOOKS:
    sales.CANCEL_IMPACT_HOOKS.append(preorder.cancel_impact)
if preorder.on_order_cancelled not in sales.ORDER_CANCEL_HOOKS:
    sales.ORDER_CANCEL_HOOKS.append(preorder.on_order_cancelled)
if job_flags not in sales.ORDER_FLAG_CHECKS:
    sales.ORDER_FLAG_CHECKS.append(job_flags)
if planning.plate_started_lines not in sales.PLATE_STARTED_CHECKS:
    sales.PLATE_STARTED_CHECKS.append(planning.plate_started_lines)
if planning.on_design_swap not in sales.DESIGN_SWAP_HOOKS:
    sales.DESIGN_SWAP_HOOKS.append(planning.on_design_swap)
if planning.on_design_attached not in sales.DESIGN_ATTACH_HOOKS:
    sales.DESIGN_ATTACH_HOOKS.append(planning.on_design_attached)
if on_plate_type not in sales.PLATE_TYPE_HOOKS:
    sales.PLATE_TYPE_HOOKS.append(on_plate_type)
if on_lines_cancelled not in sales.LINE_CANCEL_HOOKS:
    sales.LINE_CANCEL_HOOKS.append(on_lines_cancelled)
if mes.on_print_date not in planning.PLAN_DATE_HOOKS:
    planning.PLAN_DATE_HOOKS.append(mes.on_print_date)
if planning.on_line_hold not in sales.LINE_HOLD_HOOKS:
    sales.LINE_HOLD_HOOKS.append(planning.on_line_hold)
if planning.notify_material_change not in material.SCHEDULE_CHANGE_HOOKS:
    material.SCHEDULE_CHANGE_HOOKS.append(planning.notify_material_change)
