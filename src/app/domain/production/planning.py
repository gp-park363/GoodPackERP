"""작업지시·인쇄 계획 보드·소부 작업 목록 (설계서 11장, 개발 계획 M4).

- 작업지시는 Job 생성 때 확정 라우팅(Split 전) 줄마다 만든다. 일정은 없다.
- OP01 인쇄 작업지시를 보드에서 인쇄기 × 일자 × 순번으로 편성 → 확정(운영 규칙: 당일 + 다음 날).
- 소부(OP00)는 자체 일정이 없다. 확정된 인쇄 계획에서 필요 시각을 이어받는다 (Pull).
  필요 시각 = 인쇄 예정 시작 − 소부 리드타임. 인쇄 순서가 바뀌면 목록이 다시 정렬된다.
- 예정 시작·종료 시각은 저장하지 않고 순번과 예상 작업 시간으로 그때그때 계산한다.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.calc import ceil_int
from app.core import audit, clock, notify, numbering, setting
from app.core.auth.service import users_with_permission
from app.core.errors import BusinessError
from app.domain.masterdata.models import Equipment
from app.domain.material import service as material
from app.domain.production.models import (
    JOB_ENDED,
    Job,
    JobItem,
    PrepTask,
    PrintPlan,
    WorkOrder,
)
from app.domain.sales import service as sales
from app.domain.sales.models import SalesOrder, SalesOrderLine

PRINT, PLATE = "OP01", "OP00"
ACTIVE_PLAN = ("planned", "confirmed")

# ================================================================ 작업지시


def create_work_orders(db: Session, job: Job) -> list[WorkOrder]:
    """확정 라우팅 줄마다 작업지시 (번호 = Job 번호 + 라우팅 순번)."""
    if job.work_orders:
        return list(job.work_orders)
    for r in job.routing:
        plate = r.process_code == PLATE
        job.work_orders.append(
            WorkOrder(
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
        )
    db.flush()
    return list(job.work_orders)


def ensure_work_orders(db: Session) -> int:
    """M4 전에 만든 Job에 작업지시를 붙인다 (데모·이관용)."""
    n = 0
    for job in db.scalars(select(Job).where(Job.status.notin_(JOB_ENDED))).unique():
        if not job.work_orders:
            create_work_orders(db, job)
            n += 1
    return n


def wo_of(job: Job, process_code: str) -> WorkOrder | None:
    return next(
        (w for w in job.work_orders if w.process_code == process_code and not w.is_outsourced),
        None,
    )


def _job(db: Session, wo: WorkOrder) -> Job:
    job = db.get(Job, wo.job_id)
    assert job is not None
    return job


def design_pending(job: Job) -> list[str]:
    """디자인 컨펌 전 품목 코드 (조건부 확정 수주, v1.4 3.6). 관문: 판배열·소부·외주 인쇄 발주."""
    return [
        ji.item.code
        for ji in job.items
        if ji.order_line.status != "cancelled" and not sales.design_ready(ji.order_line)
    ]


def design_gate(job: Job) -> str | None:
    pending = design_pending(job)
    return f"디자인 컨펌 대기 ({', '.join(pending)})" if pending else None


def start_conditions(db: Session, wo: WorkOrder) -> list[str]:
    """착수 조건 (11.4) 중 아직 안 된 것. 빈 목록이면 착수 가능."""
    job = _job(db, wo)
    tasks = {t.task_code: t for t in job.prep_tasks}

    def prep_open(code: str) -> bool:
        t = tasks.get(code)
        return t is not None and t.status not in ("done", "skipped")

    out: list[str] = []
    if job.status == "hold":
        out.append(f"Job 보류: {job.hold_reason or ''}".strip())
    if wo.process_code == PLATE:
        gate = design_gate(job)
        if gate:
            out.append(gate)
        if prep_open("PP02"):
            out.append("판배열(PP02) 미완료")
        printing = wo_of(job, PRINT)
        plan = _plan(db, printing) if printing else None
        if plan is None or plan.status == "planned":
            out.append("인쇄 계획 미확정")
    elif wo.process_code == PRINT:
        plate = wo_of(job, PLATE)
        if plate is not None and plate.status != "done":
            out.append("소부(OP00) 미완료")
        if material.sheet_status(db, job)[0] != "received":
            out.append("시트 자재 미입고")
    elif wo.process_code == "OP03" and prep_open("PP04"):
        out.append("박·형압판(PP04) 미준비")
    elif wo.process_code == "OP05" and prep_open("PP03"):
        out.append("목형(PP03) 미준비")
    return out


# ================================================================ 인쇄 계획 보드


def printers(db: Session) -> list[Equipment]:
    return list(
        db.scalars(
            select(Equipment)
            .where(Equipment.process_code == PRINT, Equipment.is_active.is_(True))
            .order_by(Equipment.code)
        )
    )


def est_minutes(db: Session, wo: WorkOrder, eq: Equipment | None) -> int:
    """예상 작업 시간 = 전환 준비 + 투입 시트 ÷ 인쇄 속도."""
    sph = (eq.sheets_per_hour if eq else None) or setting.get(db, setting.PRINT_SHEETS_PER_HOUR)
    run = ceil_int(Decimal(wo.planned_qty) * 60 / Decimal(max(sph, 1)))
    return setting.get(db, setting.MAKEREADY_MINUTES) + run


def blocked_reason(job: Job, *, tentative: bool = False) -> str | None:
    """편성·확정 불가 (11.2): Job 보류, 디자인 컨펌 대기, 판배열 미완료.
    tentative=True(가편성)면 디자인 미확정 Job은 편성할 수 있다 (판배열은 컨펌 뒤라 미완료여도).
    확정(confirm)은 디자인 컨펌과 판배열이 끝나야 한다 (v1.4 3.9)."""
    if job.status == "hold":
        return f"Job 보류 ({job.hold_reason or '사유 없음'})"
    if job.status == "cancelled":
        return "취소된 Job"
    if job.status in ("split", "closed"):
        return "종료된 Job"
    gate = design_gate(job)
    if gate and not tentative:
        return gate
    pp02 = next((t for t in job.prep_tasks if t.task_code == "PP02"), None)
    if pp02 is not None and pp02.status not in ("done", "skipped") and not gate:
        return "판배열(PP02) 미완료"
    return None


@dataclass
class Card:
    wo: WorkOrder
    job: Job
    plan: PrintPlan | None
    minutes: int
    signal: str  # rules.SIGNAL 키
    signal_date: date | None
    start: datetime | None = None
    end: datetime | None = None
    warnings: list[str] = field(default_factory=list)


def _signal(db: Session, job: Job, plan_date: date | None, today: date) -> tuple[str, date | None]:
    if blocked_reason(job, tentative=True):
        return "blocked", None
    return material.sheet_status(db, job, today)


def _warnings(card: Card, today: date) -> list[str]:
    out = []
    pd = card.plan.plan_date if card.plan else None
    if design_pending(card.job):
        out.append("디자인 미확정 (가편성만)")
    if card.signal == "waiting":
        out.append("자재 회신 대기")
    elif card.signal == "late":
        out.append("자재 확약일 지남 (미입고)")
    elif card.signal == "confirmed" and pd and card.signal_date and pd < card.signal_date:
        out.append(f"자재 확약일({card.signal_date:%m/%d}) 전 편성")
    if pd and card.job.due_date and pd > card.job.due_date:
        out.append("납기 뒤 편성")
    return out


def _card(db: Session, wo: WorkOrder, plan: PrintPlan | None, today: date) -> Card:
    job = _job(db, wo)
    sig, sig_date = _signal(db, job, plan.plan_date if plan else None, today)
    c = Card(wo, job, plan, est_minutes(db, wo, plan.equipment if plan else None), sig, sig_date)
    c.warnings = _warnings(c, today)
    return c


def day_start(db: Session, d: date) -> datetime:
    t = time.fromisoformat(setting.get(db, setting.PRINT_DAY_START))
    return datetime.combine(d, t, tzinfo=clock.local_tz())


def cell_plans(db: Session, equipment_id: int, plan_date: date) -> list[PrintPlan]:
    return list(
        db.scalars(
            select(PrintPlan)
            .where(PrintPlan.equipment_id == equipment_id, PrintPlan.plan_date == plan_date)
            .order_by(PrintPlan.seq, PrintPlan.id)
        ).unique()
    )


def _timed(db: Session, plans: list[PrintPlan], today: date) -> list[Card]:
    cards = [_card(db, p.work_order, p, today) for p in plans]
    if plans:
        at = day_start(db, plans[0].plan_date)
        for c in cards:
            c.start, c.end = at, at + timedelta(minutes=c.minutes)
            at = c.end
    return cards


@dataclass
class Board:
    days: list[date]
    printers: list[Equipment]
    cells: dict[tuple[int, date], list[Card]]
    pool: list[Card]
    confirm_until: date


def board(db: Session, start: date, days: int = 5) -> Board:
    today = clock.today()
    dates = [start + timedelta(days=i) for i in range(days)]
    eqs = printers(db)
    plans = db.scalars(
        select(PrintPlan)
        .where(PrintPlan.plan_date.between(dates[0], dates[-1]))
        .order_by(PrintPlan.equipment_id, PrintPlan.plan_date, PrintPlan.seq, PrintPlan.id)
    ).unique()
    grouped: dict[tuple[int, date], list[PrintPlan]] = {}
    for p in plans:
        grouped.setdefault((p.equipment_id, p.plan_date), []).append(p)
    cells = {key: _timed(db, ps, today) for key, ps in grouped.items()}
    planned_ids = select(PrintPlan.work_order_id)
    pool_wos = db.scalars(
        select(WorkOrder)
        .join(Job)
        .where(
            WorkOrder.process_code == PRINT,
            WorkOrder.is_outsourced.is_(False),
            WorkOrder.status.in_(("waiting",)),
            WorkOrder.id.notin_(planned_ids),
            Job.status.notin_(JOB_ENDED),
        )
        .order_by(Job.due_date.nulls_last(), Job.code)
    ).unique()
    pool = [_card(db, wo, None, today) for wo in pool_wos]
    return Board(dates, eqs, cells, pool, confirm_until(db, today))


def confirm_until(db: Session, today: date | None = None) -> date:
    """확정 범위 마지막 날 (미결 7, 기본 당일 + 다음 날)."""
    today = today or clock.today()
    return today + timedelta(days=max(setting.get(db, setting.PLAN_CONFIRM_DAYS), 1) - 1)


def _plan(db: Session, wo: WorkOrder) -> PrintPlan | None:
    return db.scalar(select(PrintPlan).where(PrintPlan.work_order_id == wo.id))


def _renumber(db: Session, plans: list[PrintPlan]) -> None:
    for i, p in enumerate(plans, start=1):
        p.seq = i
    db.flush()


# 인쇄 예정일이 정해지거나 바뀌면 (Job, 새 날짜) → 안내 문구. mes가 출력소 납기를 맞춘다.
PLAN_DATE_HOOKS: list[Callable[[Session, Job, date], list[str]]] = []


def place(
    db: Session, wo: WorkOrder, equipment_id: int, plan_date: date, index: int | None = None
) -> list[str]:
    """편성·이동 (드래그). index는 칸 안 위치(0부터). 경고 목록을 돌려준다 (막지는 않음)."""
    if wo.process_code != PRINT or wo.is_outsourced:
        raise BusinessError("사내 인쇄(OP01) 작업지시만 편성할 수 있어요.")
    if wo.status not in ("waiting",):
        raise BusinessError("이미 시작했거나 끝난 인쇄는 옮길 수 없어요.")
    eq = db.get(Equipment, equipment_id)
    if eq is None or eq.process_code != PRINT:
        raise BusinessError("인쇄기를 골라 주세요.")
    job = _job(db, wo)
    why = blocked_reason(job, tentative=True)
    if why:
        raise BusinessError(f"편성할 수 없어요: {why}")
    plan = _plan(db, wo)
    old_cell = (plan.equipment_id, plan.plan_date) if plan else None
    if plan is None:
        plan = PrintPlan(work_order_id=wo.id, equipment_id=eq.id, plan_date=plan_date, seq=0)
        db.add(plan)
        db.flush()
        action = "plan"
    else:
        action = "move"
        plan.equipment_id, plan.plan_date = eq.id, plan_date
        if plan.status == "confirmed" and (plan_date > confirm_until(db) or design_gate(job)):
            plan.status = "planned"  # 확정 범위 밖으로 밀리면 다시 계획
            plan.confirmed_at = None
        db.flush()
    others = [p for p in cell_plans(db, eq.id, plan_date) if p.id != plan.id]
    pos = len(others) if index is None else max(0, min(index, len(others)))
    _renumber(db, [*others[:pos], plan, *others[pos:]])
    if old_cell and old_cell != (eq.id, plan_date):
        _renumber(db, cell_plans(db, *old_cell))
    db.refresh(plan)
    card = _card(db, wo, plan, clock.today())
    notes: list[str] = []
    if old_cell is None or old_cell[1] != plan_date:
        for hook in PLAN_DATE_HOOKS:
            notes += hook(db, job, plan_date)
    audit.record(
        db,
        action,
        "print_plan",
        plan.id,
        summary=f"{wo.code} → {eq.code} {plan_date:%m/%d} {plan.seq}번",
    )
    return [*card.warnings, *notes]


def unplace(db: Session, wo: WorkOrder) -> None:
    plan = _plan(db, wo)
    if plan is None:
        return
    if plan.status not in ACTIVE_PLAN:
        raise BusinessError("진행 중이거나 끝난 인쇄는 편성을 뺄 수 없어요.")
    cell = (plan.equipment_id, plan.plan_date)
    db.delete(plan)
    db.flush()
    _renumber(db, cell_plans(db, *cell))
    audit.record(db, "unplan", "work_order", wo.id, summary=f"{wo.code} 편성 해제")


def confirm(db: Session, until: date | None = None) -> tuple[int, list[str]]:
    """확정 범위(기본 당일 + 다음 날)의 계획을 확정한다. 편성 불가 Job은 건너뛴다."""
    until = until or confirm_until(db)
    n, skipped = 0, []
    for p in db.scalars(
        select(PrintPlan)
        .where(PrintPlan.status == "planned", PrintPlan.plan_date <= until)
        .order_by(PrintPlan.plan_date, PrintPlan.equipment_id, PrintPlan.seq)
    ).unique():
        why = blocked_reason(_job(db, p.work_order))
        if why:
            skipped.append(f"{p.work_order.code}: {why}")
            continue
        p.status, p.confirmed_at = "confirmed", clock.now()
        n += 1
    if n:
        audit.record(db, "confirm", "print_plan", None, summary=f"{until:%m/%d}까지 {n}건 확정")
    return n, skipped


# ================================================================ 소부 작업 목록 (11.3)


@dataclass
class PlateRow:
    wo: WorkOrder  # OP00
    job: Job
    plan: PrintPlan  # 그 Job의 인쇄 계획
    print_start: datetime
    need_at: datetime
    material: str  # rules.SIGNAL 키
    preview: bool  # 계획(미확정) → 미리보기


def plate_list(db: Session, *, preview: bool = False) -> list[PlateRow]:
    """확정된 인쇄 계획의 OP00, 재소부 먼저 → 필요 시각순. preview=True면 계획 상태도 (흐리게)."""
    today = clock.today()
    lead = timedelta(minutes=setting.get(db, setting.PLATE_LEAD_MINUTES))
    statuses = ("confirmed", "running", "planned") if preview else ("confirmed", "running")
    plans = db.scalars(
        select(PrintPlan)
        .where(PrintPlan.status.in_(statuses), PrintPlan.plan_date >= today - timedelta(days=7))
        .order_by(PrintPlan.plan_date, PrintPlan.equipment_id, PrintPlan.seq)
    ).unique()
    times: dict[int, datetime] = {}
    cells: dict[tuple[int, date], list[PrintPlan]] = {}
    for p in plans:
        cells.setdefault((p.equipment_id, p.plan_date), []).append(p)
    for eq_id, d in cells:
        # 시작 시각은 칸 전체(미확정 포함) 순번으로 계산해야 보드와 같다
        for c in _timed(db, cell_plans(db, eq_id, d), today):
            if c.plan and c.start:
                times[c.plan.id] = c.start
    rows: list[PlateRow] = []
    for ps in cells.values():
        for p in ps:
            job = _job(db, p.work_order)
            plate = wo_of(job, PLATE)
            if plate is None or plate.status in ("done", "cancelled"):
                continue
            start = times[p.id]
            rows.append(
                PlateRow(
                    plate,
                    job,
                    p,
                    start,
                    start - lead,
                    material.sheet_status(db, job, today)[0],
                    p.status == "planned",
                )
            )
    rows.sort(key=lambda r: (r.preview, not r.wo.urgent, r.need_at))
    return rows


def needs_film(wo: WorkOrder) -> bool:
    """PS판은 소부 안에서 필름 출력을 먼저 한다 (v1.4 3.10)."""
    return wo.detail is not None and wo.detail.code == "PS"


def film_done(db: Session, wo: WorkOrder) -> None:
    """PS판 필름 출력 완료 (사내). 소부를 시작한 뒤에 한다."""
    if wo.process_code != PLATE or not needs_film(wo):
        raise BusinessError("PS판 소부 작업지시만 필름 출력이 있어요.")
    if wo.status not in ("working", "remake"):
        raise BusinessError("소부를 시작한 뒤 필름 출력 완료를 눌러 주세요.")
    wo.film_done_at = clock.now()
    audit.record(db, "film_done", "work_order", wo.id, summary=f"{wo.code} 필름 출력 완료")


def set_plate_status(
    db: Session,
    wo: WorkOrder,
    status: str,
    note: str | None = None,
    plates: int | None = None,
) -> None:
    """대기 → 소부 중 → 완료(인쇄기 전달) / 불량 재소부(목록 맨 위 긴급 추가, 11.5).
    재소부는 다시 만드는 판 수(plates, 비우면 전체)만큼 판재 소요를 더한다 (v1.4 3.10)."""
    if wo.process_code != PLATE:
        raise BusinessError("소부 작업지시가 아니에요.")
    if status == "working":
        unmet = start_conditions(db, wo)
        if unmet:
            raise BusinessError("아직 소부를 시작할 수 없어요: " + ", ".join(unmet))
        wo.started_at = clock.now()
    elif status == "done":
        if wo.status not in ("working", "remake"):
            raise BusinessError("소부 중인 작업만 완료할 수 있어요.")
        if needs_film(wo) and wo.film_done_at is None:
            raise BusinessError("PS판은 필름 출력을 먼저 끝내 주세요.")
        wo.done_at, wo.urgent = clock.now(), False
    elif status == "remake":
        if wo.status != "done":
            raise BusinessError("완료된 판만 재소부할 수 있어요.")
        if not note:
            raise BusinessError("재소부 사유를 넣어 주세요 (예: 인쇄 중 판 불량).")
        job = _job(db, wo)
        n = plates or job.plates
        if n <= 0 or n > job.plates:
            raise BusinessError(f"재소부 판 수는 1~{job.plates}장이에요.")
        wo.urgent, wo.done_at = True, None  # PS 필름은 다시 쓴다
        material.add_plate_requirement(db, job, n, f"재소부 {n}판: {note}")
        _notify_planners(db, f"재소부 {wo.code}", note, "/production/plates")
        # 소부는 출력실 (12/16): 긴급 재소부를 소부 담당에게도 알린다
        planners = set(users_with_permission(db, "production.plan.edit"))
        ids = [
            i
            for i in users_with_permission(db, "production.plate.edit", explicit=True)
            if i not in planners
        ]
        if ids:
            notify.notify(
                db, "plan.change", f"긴급 재소부 {wo.code}", body=note,
                link="/production/plates", user_ids=ids,
            )  # fmt: skip
    elif status != "waiting":
        raise BusinessError("알 수 없는 상태예요.")
    wo.status = status
    wo.note = note or wo.note
    audit.record(db, status, "work_order", wo.id, summary=f"{wo.code} {note or ''}".strip())


def _notify_planners(db: Session, title: str, body: str | None, link: str) -> None:
    ids = users_with_permission(db, "production.plan.edit")
    if ids:
        notify.notify(db, "plan.change", title, body=body, link=link, user_ids=ids)


# ================================================================ 디자인 컨펌 기한 (v1.4 3.6)


@dataclass
class DesignDue:
    job: Job
    items: list[str]  # 컨펌 전 품목 코드
    plan_due: date | None  # 인쇄 시작 − 소부 리드타임 − 판배열 리드타임
    deadline: date | None  # = plan_due (조건부 확정의 컨펌 기한은 없앰, 변경 검토 6장 Q4)

    @property
    def order(self) -> SalesOrder:
        return self.job.order


def design_due_list(db: Session, jobs: Iterable[Job] | None = None) -> list[DesignDue]:
    """디자인 컨펌 전인 진행 중 Job과 컨펌 기한 (기한 이른 순). jobs를 주면 그 Job만."""
    plate_lead = timedelta(minutes=setting.get(db, setting.PLATE_LEAD_MINUTES))
    prep_lead = timedelta(days=setting.get(db, setting.LAYOUT_PREP_LEAD_DAYS))
    out: list[DesignDue] = []
    if jobs is None:
        jobs = db.scalars(select(Job).where(Job.status.notin_(JOB_ENDED)).order_by(Job.code))
    for job in jobs:
        pending = design_pending(job) if job.status not in JOB_ENDED else []
        if not pending:
            continue
        printing = wo_of(job, PRINT)
        plan = _plan(db, printing) if printing else None
        plan_due = None
        if plan is not None and plan.status in ACTIVE_PLAN:
            start = day_start(db, plan.plan_date) - plate_lead - prep_lead
            plan_due = clock.to_local(start).date()
        out.append(DesignDue(job, pending, plan_due, plan_due))
    out.sort(key=lambda r: (r.deadline is None, r.deadline or date.max, r.job.code))
    return out


def design_late(
    db: Session, today: date | None = None, jobs: Iterable[Job] | None = None
) -> list[DesignDue]:
    today = today or clock.today()
    return [r for r in design_due_list(db, jobs) if r.deadline and r.deadline <= today]


def notify_design_due(db: Session, today: date | None = None) -> int:
    """컨펌 기한이 지난(오늘 포함) Job을 영업(확정자)·디자인·생산관리에 알린다. 매일 아침 작업."""
    design_ids = users_with_permission(db, "sales.design.edit")
    plan_ids = users_with_permission(db, "production.plan.edit")
    n = 0
    for r in design_late(db, today):
        ids = {*design_ids, *plan_ids}
        if r.order.confirmed_by:
            ids.add(r.order.confirmed_by)
        if not ids:
            continue
        notify.notify(
            db,
            "order.design_due",
            f"디자인 컨펌 기한 {r.deadline:%m/%d} 지남: {r.job.code}",
            body=f"컨펌 전 {', '.join(r.items)}. 늦어지면 판배열·소부·인쇄 일정이 밀려요.",
            link=f"/sales/orders/{r.order.id}",
            entity="job",
            entity_id=r.job.id,
            user_ids=sorted(ids),
        )
        n += 1
    return n


# ================================================================ 변경 처리 (11.5)


def _reopen_layout_prep(db: Session, job: Job, why: str | None) -> None:
    """디자인 변경 → 판배열·출력 데이터(PP02) 재작업 (23.2 #21). 재사용으로 없었으면 새로."""
    if not any(ji.item.print_method in ("offset", "flexo") for ji in job.items):
        return
    note = f"재작업: {why or '디자인 변경'}"
    task = next((t for t in job.prep_tasks if t.task_code == "PP02"), None)
    if task is None:
        job.prep_tasks.append(
            PrepTask(
                code=numbering.next_number(db, "prep_task", job_no=job.code, task_code="PP02"),
                task_code="PP02",
                reason=note,
                status="open",
            )
        )
    elif task.status in ("done", "skipped", "working"):
        task.status, task.done_at, task.note = "open", None, note
    db.flush()


def plate_started_lines(db: Session, lines: list[SalesOrderLine]) -> set[int]:
    """디자인 변경 때 보류할 라인: 그 Job이 소부(없으면 인쇄)를 시작했는지 (v1.4 3.6 7.8)."""
    out: set[int] = set()
    for ln in lines:
        for ji in db.scalars(select(JobItem).where(JobItem.order_line_id == ln.id)):
            job = db.get(Job, ji.job_id)
            if job is None or job.status in JOB_ENDED:
                continue
            wo = wo_of(job, PLATE) or wo_of(job, PRINT)
            if wo is not None and (wo.status != "waiting" or wo.started_at is not None):
                out.add(ln.id)
    return out


def on_design_swap(db: Session, lines: list[SalesOrderLine], why: str) -> None:
    """소부 전 디자인 변경: Job 보류 없이 디자인 버전만 바꾸고 판배열(PP02)을 다시 한다.
    새 버전이 컨펌될 때까지 소부·편성 확정은 관문에서 막힌다."""
    job_ids = set(
        db.scalars(select(JobItem.job_id).where(JobItem.order_line_id.in_([ln.id for ln in lines])))
    )
    for job_id in job_ids:
        job = db.get(Job, job_id)
        if job is None or job.status in JOB_ENDED:
            continue
        for ji in job.items:
            ji.design = ji.order_line.design
        _reopen_layout_prep(db, job, why)
        material.refresh_job_dates(db, job)
        printing = wo_of(job, PRINT)
        plan = _plan(db, printing) if printing else None
        if plan is not None and plan.status in ACTIVE_PLAN:
            if plan.status == "confirmed":
                plan.status, plan.confirmed_at = "planned", None  # 컨펌·판배열 뒤 다시 확정
            _notify_planners(
                db,
                f"디자인 변경 {job.code}",
                f"{why}: 판배열 재작업, 재컨펌 전까지 가편성",
                "/production/plan",
            )
        audit.record(db, "design_swap", "job", job.id, summary=f"{job.code} {why}")


def on_line_hold(db: Session, lines: list[SalesOrderLine], held: bool) -> None:
    """디자인 변경으로 수주 라인 보류 → Job 보류·편성 해제·소부한 판 폐기. 해제되면 다시 준비 중."""
    if not lines:
        return
    job_ids = set(
        db.scalars(select(JobItem.job_id).where(JobItem.order_line_id.in_([ln.id for ln in lines])))
    )
    for job_id in job_ids:
        job = db.get(Job, job_id)
        if job is None or job.status in JOB_ENDED:
            continue
        if held:
            job.status = "hold"
            job.hold_reason = lines[0].hold_reason
            removed = []
            for wo in job.work_orders:
                plan = _plan(db, wo)
                if plan is not None and plan.status in ACTIVE_PLAN:
                    unplace(db, wo)
                    removed.append(wo.code)
                if wo.process_code == PLATE and wo.status in ("working", "done"):
                    wo.status, wo.note = "waiting", "판 폐기 (디자인 변경, 재소부 필요)"
            _reopen_layout_prep(db, job, lines[0].hold_reason)
            if removed:
                _notify_planners(
                    db,
                    f"편성 해제 {job.code}",
                    f"디자인 변경으로 Job 보류: {', '.join(removed)}",
                    "/production/plan",
                )
        elif job.status == "hold":
            job.status, job.hold_reason = "preparing", None
            for ji in job.items:  # 재컨펌된 디자인 버전으로 (재주문 판배열 재사용 판단 기준)
                ji.design_id = ji.order_line.design_id
            material.refresh_job_dates(db, job)
        audit.record(db, "hold" if held else "release", "job", job.id, summary=job.code)


def cancel_job(db: Session, job: Job, reason: str | None) -> list[str]:
    """수주 취소 → Job 취소: 편성 해제, 남은 작업지시 취소, 소부한 판 폐기 (손실 원가, 12.1)."""
    removed, scrapped = [], []
    for wo in job.work_orders:
        plan = _plan(db, wo)
        if plan is not None and plan.status in ACTIVE_PLAN:
            unplace(db, wo)
            removed.append(wo.code)
        if wo.status in ("waiting", "working", "remake"):
            wo.status = "cancelled"
        elif wo.process_code == PLATE and wo.status == "done":
            wo.note = "판 폐기 (Job 취소)"
            scrapped.append(wo.code)
    job.status, job.hold_reason = "cancelled", reason or "수주 취소"
    job.cancelled_at = clock.now()
    if removed:
        body = f"수주 취소로 Job 취소: {', '.join(removed)}"
        _notify_planners(db, f"편성 해제 {job.code}", body, "/production/plan")
    audit.record(db, "cancel", "job", job.id, summary=f"{job.code} {reason or ''}".strip())
    return [f"판 폐기 {c} (손실 원가)" for c in scrapped]


def plans_behind_material(db: Session, jobs: list[Job]) -> list[PrintPlan]:
    """자재 확약일 변경 영향: 편성일이 새 편성 가능일보다 앞선 계획 (11.5)."""
    out = []
    for job in jobs:
        printing = wo_of(job, PRINT)
        plan = _plan(db, printing) if printing else None
        if (
            plan
            and plan.status in ACTIVE_PLAN
            and (job.ready_date is None or plan.plan_date < job.ready_date)
        ):
            out.append(plan)
    return out


def notify_material_change(db: Session, jobs: list[Job]) -> list[PrintPlan]:
    hit = plans_behind_material(db, jobs)
    if hit:
        _notify_planners(
            db,
            "자재 일정 변경: 인쇄 계획 확인",
            ", ".join(f"{p.work_order.code} {p.plan_date:%m/%d}" for p in hit),
            "/production/plan",
        )
    return hit
