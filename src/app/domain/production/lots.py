"""분할 납품 (12/18): 인쇄는 한 번, 후공정은 납품 요청에 맞춰 Lot별로.

영업이 수주 라인에 '분할 납품'을 표시하면 생산 확정 때 Job은 만들되 작업지시는 만들지 않는다
(Job 상태 '분할 확인 대기'). 준비 작업(판·목형)과 자재 소요는 전체 수량으로 잡는다.

생산관리가 확인하면
1) [인쇄 진행]: 소부·인쇄까지(인쇄 줄 앞쪽) 작업지시를 전체 수량으로 만든다 (모 Job)
2) [후공정 Lot 만들기]: 인쇄 뒤 공정을 하위 Job(모 Job 번호-L1, L2 …)으로, 그 Lot 시트 수만큼.
   하위 Job은 자기 작업지시·외주 발주·재공·Split·출하를 가진다 (지금 Job 흐름 그대로).
   하위 Job의 첫 공정은 모 Job 인쇄가 끝나야 착수한다. 인쇄한 시트를 쓰므로 원지를 다시 빼지 않는다.
"""

from __future__ import annotations

from datetime import date
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit, notify, numbering
from app.core.auth.service import users_with_permission
from app.core.errors import BusinessError
from app.domain.production import planning
from app.domain.production.models import JOB_ENDED, Job, JobItem, JobRouting, WorkOrder
from app.domain.sales.models import DeliveryCall, SalesOrderLine

PRE_PROCESSES = (planning.PLATE, planning.PRINT)


def is_split_delivery(job: Job) -> bool:
    return any(ji.order_line.split_delivery for ji in job.items)


def split_at(job: Job) -> int | None:
    """인쇄까지 = 마지막 소부·인쇄 줄의 순번. 인쇄가 없으면(무지) None: 모두 후공정."""
    seqs = [r.seq for r in job.routing if r.process_code in PRE_PROCESSES]
    return max(seqs) if seqs else None


def pre_routing(job: Job) -> list[JobRouting]:
    cut = split_at(job)
    return [] if cut is None else [r for r in job.routing if r.seq <= cut]


def post_routing(job: Job) -> list[JobRouting]:
    cut = split_at(job)
    return [r for r in job.routing if cut is None or r.seq > cut]


def lots_of(db: Session, job: Job) -> list[Job]:
    return list(
        db.scalars(select(Job).where(Job.parent_job_id == job.id).order_by(Job.lot_no)).unique()
    )


def parent_of(db: Session, job: Job) -> Job | None:
    return db.get(Job, job.parent_job_id) if job.parent_job_id else None


def to_review(db: Session, job: Job) -> None:
    """생산 확정 때: 분할 납품 Job은 작업지시 없이 확인 대기 → 생산관리에 알림."""
    job.status = "review"
    ids = users_with_permission(db, "production.plan.edit", explicit=True)
    if ids:
        notify.notify(
            db,
            "job.split_review",
            f"분할 납품 Job 확인: {job.code}",
            body="인쇄는 전체 수량으로 한 번, 후공정은 납품 요청에 맞춰 Lot으로 나눠 주세요.",
            link=f"/production/jobs/{job.id}",
            entity="job",
            entity_id=job.id,
            user_ids=ids,
        )


def _make_wos(db: Session, job: Job, rows: list[JobRouting]) -> list[WorkOrder]:
    made = []
    for r in rows:
        plate = r.process_code == planning.PLATE
        wo = WorkOrder(
            code=numbering.next_number(db, "work_order", parent_no=job.code, routing_seq=r.seq),
            routing_seq=r.seq,
            process_code=r.process_code,
            process_detail_id=r.process_detail_id,
            is_outsourced=r.is_outsourced,
            partner_id=r.partner_id,
            planned_qty=job.plates if plate else job.input_sheets,
            unit_code="PLATE" if plate else "SHT",
            status="waiting",
        )
        job.work_orders.append(wo)
        made.append(wo)
    db.flush()
    return made


def start_print(db: Session, job: Job) -> list[WorkOrder]:
    """[인쇄 진행]: 분할 확인 대기 Job의 소부·인쇄까지 작업지시를 전체 수량으로 만든다."""
    from app.domain.mes import service as mes

    if job.status != "review":
        raise BusinessError("분할 확인 대기 Job만 인쇄를 시작해요.")
    made = _make_wos(db, job, pre_routing(job))
    job.status = "preparing"
    mes.create_outsource_orders(db, job)
    audit.record(
        db, "split_start", "job", job.id,
        summary=f"{job.code} 분할 납품: 인쇄까지 작업지시 {len(made)}개 ({job.input_sheets}매)",
    )  # fmt: skip
    return made


def assigned_sheets(db: Session, job: Job) -> int:
    return sum(lot.input_sheets for lot in lots_of(db, job) if lot.status != "cancelled")


def _scale(q: Decimal, sheets: int, total: int) -> Decimal:
    if total <= 0:
        return Decimal(0)
    return (q * sheets / total).to_integral_value(rounding=ROUND_FLOOR)


def _expected(job: Job, ji: JobItem, sheets: int) -> Decimal:
    """Lot 예상 양품 = 시트 × 조 × 누적 수율 (인쇄 뒤 공정 수율도 들어 있어 보수적)."""
    return (Decimal(sheets) * ji.up * job.yield_rate).to_integral_value(rounding=ROUND_FLOOR)


def sheets_for(job: Job, order_line_id: int, qty: Decimal) -> int | None:
    """납품 요청 수량에 필요한 시트 수 (화면 제안값)."""
    ji = next((x for x in job.items if x.order_line_id == order_line_id), None)
    if ji is None or not ji.up or not job.yield_rate:
        return None
    return int((qty / (ji.up * job.yield_rate)).to_integral_value(rounding=ROUND_CEILING))


def create_lot(
    db: Session,
    parent: Job,
    sheets: int,
    due_date: date | None = None,
    call: DeliveryCall | None = None,
    note: str | None = None,
) -> Job:
    """[후공정 Lot 만들기]: 인쇄 뒤 공정을 이 시트 수로 하위 Job에. 납품 요청이 있으면 잇는다."""
    from app.domain.mes import service as mes

    if parent.parent_job_id is not None:
        raise BusinessError("Lot에서 다시 Lot을 만들 수는 없어요.")
    if not is_split_delivery(parent):
        raise BusinessError("분할 납품 Job만 후공정 Lot으로 나눠요.")
    if parent.status == "review":
        raise BusinessError("먼저 [인쇄 진행]으로 인쇄 작업지시를 만들어 주세요.")
    if parent.status in JOB_ENDED or parent.status == "hold":
        raise BusinessError("진행 중인 Job만 Lot을 만들어요.")
    if sheets <= 0:
        raise BusinessError("시트 수는 0보다 커야 해요.")
    left = parent.input_sheets - assigned_sheets(db, parent)
    if sheets > left:
        raise BusinessError(f"남은 시트가 {left:,}매예요 (투입 {parent.input_sheets:,}매).")
    rows = post_routing(parent)
    if not rows:
        raise BusinessError("인쇄 뒤 공정이 없어요.")
    if call is not None:
        if call.status != "open":
            raise BusinessError("이미 처리한 납품 요청이에요.")
        if call.order_line_id not in {ji.order_line_id for ji in parent.items}:
            raise BusinessError("이 Job의 품목 납품 요청이 아니에요.")
    n = max((lot.lot_no or 0 for lot in lots_of(db, parent)), default=0) + 1
    lot = Job(
        code=f"{parent.code}-L{n}",
        order_id=parent.order_id,
        layout_id=parent.layout_id,
        status="preparing",
        input_sheets=sheets,
        spare_sheets=0,
        plates=0,
        yield_rate=parent.yield_rate,
        due_date=due_date or (call.due_date if call else None) or parent.due_date,
        ready_date=parent.ready_date,
        expected_done=None,
        note=(note or "").strip() or None,
        parent_job_id=parent.id,
        lot_no=n,
        wip_partner_id=parent.wip_partner_id,  # 인쇄한 곳 (외주 인쇄면 그 외주처)
        wip_qty=Decimal(sheets),  # 모 Job이 인쇄한 시트 중 이 Lot 몫
    )
    db.add(lot)
    db.flush()
    for ji in parent.items:
        expected = _expected(parent, ji, sheets)
        required = (
            call.qty
            if call is not None and call.order_line_id == ji.order_line_id
            else min(_scale(ji.required_qty, sheets, parent.input_sheets), expected)
        )
        lot.items.append(
            JobItem(
                order_line_id=ji.order_line_id,
                item_id=ji.item_id,
                demand_kind=ji.demand_kind,
                design_id=ji.design_id,
                up=ji.up,
                required_qty=required,
                expected_qty=expected,
                overrun_qty=max(expected - required, Decimal(0)),
            )
        )
    for r in rows:
        lot.routing.append(
            JobRouting(
                seq=r.seq,
                process_code=r.process_code,
                process_detail_id=r.process_detail_id,
                is_outsourced=r.is_outsourced,
                partner_id=r.partner_id,
            )
        )
    db.flush()
    _make_wos(db, lot, list(lot.routing))
    mes.create_outsource_orders(db, lot)
    if call is not None:
        call.status, call.job_id = "planned", lot.id
        _tell_sales(db, call, lot)
    audit.record(
        db, "split_lot", "job", parent.id,
        summary=f"{lot.code} 후공정 Lot {sheets:,}매"
        + (f" (납품 요청 {call.qty:,.0f})" if call else ""),
    )  # fmt: skip
    close_parent_if_done(db, parent)
    return lot


def _tell_sales(db: Session, call: DeliveryCall, lot: Job) -> None:
    if call.created_by:
        notify.notify(
            db,
            "order.delivery_planned",
            f"분할 납품 요청 접수: {lot.code} {call.qty:,.0f}개",
            body=f"생산이 후공정 Lot {lot.code}을(를) 만들었어요.",
            link=f"/sales/orders/{lot.order_id}?tab=jobs",
            entity="job",
            entity_id=lot.id,
            user_ids=[call.created_by],
        )


def after_parent_result(db: Session, job: Job) -> None:
    """모 Job 실적 뒤: 아직 시작 안 한 Lot의 재공 위치를 인쇄한 곳으로 맞추고, 끝났으면 종료."""
    if job.parent_job_id is not None or not is_split_delivery(job):
        return
    for lot in lots_of(db, job):
        if lot.status in ("created", "preparing", "ready"):
            lot.wip_partner_id = job.wip_partner_id
    close_parent_if_done(db, job)


def close_parent_if_done(db: Session, job: Job) -> bool:
    """모 Job 종료 (12/18): Lot이 시트를 모두 가져가고 인쇄 작업지시가 끝났으면 '종료'.

    모 Job은 인쇄·자재 원가를 들고 있고, 후공정 원가는 Lot(하위 Job)에 따로 잡힌다."""
    if job.parent_job_id is not None or not is_split_delivery(job):
        return False
    if job.status in JOB_ENDED or job.status in ("review", "hold"):
        return False
    if assigned_sheets(db, job) < job.input_sheets:
        return False
    if any(w.status not in ("done", "cancelled") for w in job.work_orders):
        return False
    job.status = "closed"
    audit.record(
        db, "split_close", "job", job.id,
        summary=f"{job.code} 모 Job 종료: Lot {len(lots_of(db, job))}개, {job.input_sheets:,}매",
    )  # fmt: skip
    return True


def print_unmet(db: Session, job: Job) -> str | None:
    """후공정 Lot 착수 조건: 모 Job의 인쇄(소부·인쇄 작업지시)가 끝났는가."""
    parent = parent_of(db, job)
    if parent is None:
        return None
    if parent.status == "review":
        return f"모 Job {parent.code} 인쇄 시작 전"
    left = [w for w in parent.work_orders if w.status not in ("done", "cancelled")]
    if left:
        return f"모 Job {parent.code} 인쇄 미완료"
    return None


def open_calls(db: Session, job: Job) -> list[DeliveryCall]:
    line_ids = {ji.order_line_id for ji in job.items}
    if not line_ids:
        return []
    return list(
        db.scalars(
            select(DeliveryCall)
            .where(DeliveryCall.order_line_id.in_(line_ids))
            .order_by(DeliveryCall.id)
        )
    )


def lines_of(job: Job) -> list[SalesOrderLine]:
    return [ji.order_line for ji in job.items]
