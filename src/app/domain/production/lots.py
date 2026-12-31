"""분할 납품 (12/18): 인쇄는 한 번, 후공정은 납품 요청에 맞춰 Lot별로.

영업이 발주서 라인에 '분할 납품'을 표시하면 생산 확정 때 Job은 만들되 작업지시는 만들지 않는다
(Job 상태 '분할 확인 대기'). 준비 작업(판·목형)과 자재 소요는 전체 수량으로 잡는다.

생산관리가 확인하면
1) [인쇄 진행]: 출력·인쇄까지(인쇄 줄 앞쪽) 작업지시를 전체 수량으로 만든다 (모 Job)
2) [후공정 Lot 만들기]: 인쇄 뒤 공정을 하위 Job(모 Job 번호-L1, L2 …)으로, 그 Lot 시트 수만큼.
   하위 Job은 자기 작업지시·외주 발주·재공·Split·출하를 가진다 (지금 Job 흐름 그대로).
   하위 Job의 첫 공정은 모 Job 인쇄가 끝나야 착수한다. 인쇄한 시트를 쓰므로 원지를 다시 빼지 않는다.
   Lot은 영업 요청이 오면 인쇄 전에도 만든다 (계획 시트).
3) 인쇄가 끝나면 인쇄 양품 시트가 정해진다. 시작 안 한 Lot은 만든 순서로 양품을 채우고
   모자라면 마지막 Lot을 줄여 알린다. Lot 시트 = 첫 후공정 실제 투입 (시작 전이면 계획).
4) 인쇄 양품이 모두 후공정에 투입되면 모 Job 종료. 시트가 남으면 생산관리가 [모 Job 종료]
   (남은 시트는 손실, 원가는 Lot들이 투입 비율로 나눠 진다).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import audit, notify, numbering
from app.core.auth.service import users_with_permission
from app.core.errors import BusinessError
from app.domain.mes.models import WorkResult
from app.domain.production import planning
from app.domain.production.models import JOB_ENDED, Job, JobItem, JobRouting, WorkOrder
from app.domain.sales.models import DeliveryCall, SalesOrderLine

PRE_PROCESSES = (planning.PLATE, planning.PRINT)


def is_split_delivery(job: Job) -> bool:
    """분할 납품 Job. 부족분 보충 Job은 라인이 분할 납품이어도 일반 Job으로 (12/18)."""
    if job.supplement_of_id is not None:
        return False
    return any(ji.order_line.split_delivery for ji in job.items)


def split_at(job: Job) -> int | None:
    """인쇄까지 = 마지막 출력·인쇄 줄의 순번. 인쇄가 없으면(무지) None: 모두 후공정."""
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
    """[인쇄 진행]: 분할 확인 대기 Job의 출력·인쇄까지 작업지시를 전체 수량으로 만든다."""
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


def printed_sheets(db: Session, job: Job) -> int | None:
    """인쇄 양품 시트 (모 Job). 인쇄가 안 끝났으면 None. 인쇄 없는 Job(무지)은 투입 시트."""
    if job.status == "review":
        return None
    wos = [w for w in job.work_orders if w.piece_lot_id is None and w.status != "cancelled"]
    if any(w.status != "done" for w in wos):
        return None
    prints = [w for w in wos if w.process_code == planning.PRINT]
    if not prints:
        return job.input_sheets
    last = max(prints, key=lambda w: w.routing_seq)
    good = db.scalar(
        select(func.sum(WorkResult.good_qty)).where(WorkResult.work_order_id == last.id)
    )
    return job.input_sheets if good is None else int(good)  # 실적 없이 완료 처리한 경우 계획


def first_wo(lot: Job) -> WorkOrder | None:
    wos = [w for w in lot.work_orders if w.piece_lot_id is None and w.status != "cancelled"]
    return min(wos, key=lambda w: w.routing_seq) if wos else None


def lot_input(db: Session, lot: Job) -> int | None:
    """Lot 첫 후공정의 실제 투입 시트. 아직 실적이 없으면 None."""
    wo = first_wo(lot)
    if wo is None:
        return None
    got = db.scalar(select(func.sum(WorkResult.input_qty)).where(WorkResult.work_order_id == wo.id))
    return None if got is None else int(got)


def lot_sheets(db: Session, lot: Job) -> int:
    """Lot이 가져간 시트 = 실제 투입 (시작 전이면 계획 시트)."""
    got = lot_input(db, lot)
    return lot.input_sheets if got is None else got


def assigned_sheets(db: Session, job: Job) -> int:
    return sum(lot_sheets(db, lot) for lot in lots_of(db, job) if lot.status != "cancelled")


def available_sheets(db: Session, job: Job) -> int:
    """Lot에 나눌 수 있는 시트: 인쇄가 끝났으면 인쇄 양품, 전이면 계획 투입 시트."""
    printed = printed_sheets(db, job)
    return job.input_sheets if printed is None else printed


@dataclass
class SheetStatus:
    planned: int  # 계획 투입 (여분 포함)
    printed: int | None  # 인쇄 양품 (인쇄 전 None)
    used: int  # 후공정 실제 투입
    waiting: int  # 시작 안 한 Lot 계획
    left: int  # 남은 시트 (인쇄 전이면 계획 기준)


def sheet_status(db: Session, job: Job) -> SheetStatus:
    used = waiting = 0
    for lot in lots_of(db, job):
        if lot.status == "cancelled":
            continue
        got = lot_input(db, lot)
        if got is None:
            waiting += lot.input_sheets
        else:
            used += got
    printed = printed_sheets(db, job)
    base = job.input_sheets if printed is None else printed
    return SheetStatus(job.input_sheets, printed, used, waiting, base - used - waiting)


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
    printed = printed_sheets(db, parent)
    left = available_sheets(db, parent) - assigned_sheets(db, parent)
    if sheets > left:
        base = (
            f"인쇄 양품 {printed:,}매" if printed is not None else f"계획 {parent.input_sheets:,}매"
        )
        raise BusinessError(f"남은 시트가 {max(left, 0):,}매예요 ({base}).")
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
        ctp=parent.ctp,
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
    """모 Job 실적 뒤: 시작 전 Lot의 재공 위치를 인쇄한 곳으로, 인쇄가 끝났으면 양품에 맞춘다."""
    if job.parent_job_id is not None or not is_split_delivery(job):
        return
    for lot in lots_of(db, job):
        if lot.status in ("created", "preparing", "ready"):
            lot.wip_partner_id = job.wip_partner_id
    fit_to_print(db, job)
    close_parent_if_done(db, job)


def after_lot_result(db: Session, lot: Job) -> None:
    """Lot 실적 뒤: 모 Job 인쇄 양품이 모두 후공정에 들어갔으면 모 Job 종료."""
    parent = parent_of(db, lot)
    if parent is not None:
        close_parent_if_done(db, parent)


def _set_lot_sheets(db: Session, lot: Job, sheets: int) -> None:
    from app.domain.mes import service as mes

    lot.input_sheets, lot.wip_qty = sheets, Decimal(sheets)
    for w in lot.work_orders:
        if w.piece_lot_id is not None or w.status != "waiting":
            continue
        w.planned_qty = Decimal(sheets)
        os = mes.os_of(db, w)
        if os is not None and os.status in ("draft", "sent", "accepted"):
            os.qty = Decimal(sheets)
            os.amount = mes.os_price(db, w, Decimal(sheets)).amount
    for ji in lot.items:
        ji.expected_qty = _expected(lot, ji, sheets)
        ji.overrun_qty = max(ji.expected_qty - ji.required_qty, Decimal(0))


def fit_to_print(db: Session, job: Job) -> list[tuple[Job, int, int]]:
    """인쇄가 끝나면: 시작 안 한 Lot을 만든 순서로 인쇄 양품에 맞추고, 모자라면 줄여 알린다."""
    printed = printed_sheets(db, job)
    if printed is None:
        return []
    live = [lot for lot in lots_of(db, job) if lot.status != "cancelled"]
    left = printed - sum(lot_input(db, lot) or 0 for lot in live)
    cut: list[tuple[Job, int, int]] = []
    for lot in live:
        if lot_input(db, lot) is not None:
            continue
        take = max(min(lot.input_sheets, left), 0)
        if take < lot.input_sheets:
            cut.append((lot, lot.input_sheets, take))
            _set_lot_sheets(db, lot, take)
        left -= take
    if cut:
        short = sum(a - b for _, a, b in cut)
        what = ", ".join(f"{lot.code} {a:,}→{b:,}매" for lot, a, b in cut)
        audit.record(db, "split_fit", "job", job.id, summary=f"인쇄 양품 {printed:,}매: {what}")
        ids = set(users_with_permission(db, "production.plan.edit", explicit=True))
        if job.order.created_by:
            ids.add(job.order.created_by)
        if ids:
            notify.notify(
                db,
                "job.split_short",
                f"인쇄 양품 부족 {short:,}매: {job.code}",
                body=f"인쇄 양품 {printed:,}매에 맞춰 Lot 시트를 줄였어요 ({what}). "
                "납품 수량이 모자라면 추가 생산을 검토해 주세요.",
                link=f"/production/jobs/{job.id}",
                entity="job",
                entity_id=job.id,
                user_ids=sorted(ids),
            )
    return cut


def close_parent_if_done(db: Session, job: Job) -> bool:
    """모 Job 종료 (12/18): 인쇄 양품 시트가 모두 후공정에 투입됐으면 '종료'.

    모 Job은 인쇄·자재 원가를 들고 있고, 후공정 원가는 Lot(하위 Job)에 따로 잡힌다."""
    if job.parent_job_id is not None or not is_split_delivery(job):
        return False
    if job.status in JOB_ENDED or job.status in ("review", "hold"):
        return False
    printed = printed_sheets(db, job)
    if printed is None:
        return False
    live = [lot for lot in lots_of(db, job) if lot.status != "cancelled"]
    inputs = [lot_input(db, lot) for lot in live]
    if not live or any(x is None for x in inputs):
        return False
    used = sum(x or 0 for x in inputs)
    if used < printed:
        return False
    job.status = "closed"
    audit.record(
        db, "split_close", "job", job.id,
        summary=f"{job.code} 모 Job 종료: 인쇄 양품 {printed:,}매 후공정 투입 (Lot {len(live)}개)",
    )  # fmt: skip
    return True


def close_parent(db: Session, job: Job) -> int:
    """[모 Job 종료] (생산관리): 인쇄는 끝났는데 남는 시트가 있을 때. 남은 시트 = 손실.
    시작 안 한 Lot은 그대로 진행한다. 남은 시트 수를 돌려준다."""
    if job.parent_job_id is not None or not is_split_delivery(job):
        raise BusinessError("분할 납품 모 Job만 종료해요.")
    if job.status in JOB_ENDED:
        raise BusinessError("이미 끝난 Job이에요.")
    printed = printed_sheets(db, job)
    if printed is None:
        raise BusinessError("인쇄가 끝난 뒤에 종료해요.")
    if not [lot for lot in lots_of(db, job) if lot.status != "cancelled"]:
        raise BusinessError("Lot이 하나도 없어요. 먼저 후공정 Lot을 만들어 주세요.")
    left = max(printed - assigned_sheets(db, job), 0)
    job.status = "closed"
    audit.record(
        db, "split_close", "job", job.id,
        summary=f"{job.code} 모 Job 종료 (수동): 인쇄 양품 {printed:,}, 남은 {left:,}매 손실",
    )  # fmt: skip
    return left


def print_unmet(db: Session, job: Job) -> str | None:
    """후공정 Lot 착수 조건: 모 Job의 인쇄(출력·인쇄 작업지시)가 끝났는가."""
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
