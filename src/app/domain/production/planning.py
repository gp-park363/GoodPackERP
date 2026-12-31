"""작업지시·작업계획·출력 작업 목록 (설계서 11장, 개발 계획 M4, 작업계획 12/16).

- 작업지시는 Job 생성 때 확정 라우팅(Split 전) 줄마다 만든다. 일정은 없다.
- 작업계획 (12/16): 생산관리가 출력을 뺀 사내 공정 작업지시를 근무조(오늘 야간·내일 주간)에
  배정 → 한 번에 확정. 기계·순서는 선택이고, 생산현장 공정 팀장이 담당 공정에 정한다.
- 출력(OP00)은 자체 일정이 없다. 확정된 인쇄 작업계획에서 필요 시각을 이어받는다 (Pull).
  필요 시각 = 인쇄 예정 시작 − 출력 리드타임. 인쇄 순서가 바뀌면 목록이 다시 정렬된다.
- 예정 시작 시각은 저장하지 않고 근무조 시작 + 같은 기계 앞 순서 작업 시간으로 계산한다.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import ColumnElement, and_, exists, func, or_, select
from sqlalchemy.orm import Session, aliased

from app.calc import ceil_int
from app.core import audit, clock, notify, numbering, setting
from app.core.auth.service import users_with_permission
from app.core.errors import BusinessError
from app.domain.masterdata import service as md
from app.domain.masterdata import tools
from app.domain.masterdata.models import Equipment, Process
from app.domain.material import service as material
from app.domain.production import rules
from app.domain.production.models import (
    JOB_ENDED,
    SHIFTS,
    Job,
    JobItem,
    WorkOrder,
    WorkPlan,
)
from app.domain.sales import service as sales
from app.domain.sales.models import SalesOrder, SalesOrderLine

if TYPE_CHECKING:
    from app.domain.mes.models import WorkResult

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


def job_live() -> ColumnElement[bool]:
    """진행 중 Job 조건 (12/23): 끝나지 않은 Job, 또는 Split했어도 품목별 공정(Split 뒤 개체
    작업지시)이 남은 Job. Job 상태 split = 시트 공정이 끝났다는 뜻이지 Job이 끝난 게 아니다."""
    w = aliased(WorkOrder)
    pending = exists().where(
        w.job_id == Job.id, w.piece_lot_id.is_not(None), w.status.in_(("waiting", "working"))
    )
    return or_(Job.status.notin_(JOB_ENDED), and_(Job.status == "split", pending))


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
    """디자인 컨펌 전 품목 코드 (조건부 확정 발주서, v1.4
    3.6). 관문: 출력·편성 확정·외주 발주."""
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
    out: list[str] = []
    if job.status == "hold":
        out.append(f"Job 보류: {job.hold_reason or ''}".strip())
    if job.parent_job_id is not None and _is_first(job, wo):  # 후공정 Lot: 모 Job 인쇄 뒤
        from app.domain.production import lots

        why = lots.print_unmet(db, job)
        if why:
            out.append(why)
    if wo.process_code == PLATE:
        gate = design_gate(job)
        if gate:
            out.append(gate)
        printing = wo_of(job, PRINT)
        plan = _plan(db, printing) if printing else None
        if plan is None or plan.status == "planned":
            out.append("인쇄 작업계획 미확정")
    elif wo.process_code == PRINT:
        gate = design_gate(job)  # 출력이 없는 인쇄(플렉소)도 디자인을 기다린다 (12/31)
        if gate:
            out.append(gate)
        plate = material.plate_wo(job)  # 외부 출력도
        if plate is not None and plate.status not in ("done", "cancelled"):
            out.append("출력(OP00) 미완료")
        if material.sheet_status(db, job)[0] != "received":
            out.append("시트 자재 미입고")
    out += prep_unmet(job, wo)
    return out


def _is_first(job: Job, wo: WorkOrder) -> bool:
    first = next((w for w in job.work_orders if w.status != "cancelled"), None)
    return first is not None and first.id == wo.id


# 금형·판 준비 작업 → 그 판을 쓰는 공정 (12/17): 수지판 = 인쇄, 박·형압판 = 후가공, 목형 = 톰슨
PREP_OF_PROCESS = {PRINT: "PP05", "OP03": "PP04", "OP05": "PP03"}
PREP_LABEL = {"PP05": "수지판(PP05)", "PP04": "박·형압판(PP04)", "PP03": "목형(PP03)"}


def prep_unmet(job: Job, wo: WorkOrder) -> list[str]:
    """그 공정에 쓸 금형·판이 아직 준비 안 됨 (입고 전). 사내·외주 실적 모두 막는다."""
    code = PREP_OF_PROCESS.get(wo.process_code)
    if code == "PP04" and wo.detail is not None and wo.detail.code not in tools.FOIL_DETAILS:
        return []  # 실크 등 박·형압판을 쓰지 않는 후가공은 기다리지 않는다 (12/31)
    t = next((t for t in job.prep_tasks if t.task_code == code), None) if code else None
    if code is None or t is None or t.status in ("done", "skipped"):
        return []
    if code == "PP03":  # 목형은 목형실 관리 (12/18): 상태를 그대로 보인다
        state = "목형실 발주 전" if t.ordered_at is None else "발주됨, 입고 전"
        return [f"{PREP_LABEL[code]} 미준비 ({state})"]
    return [f"{PREP_LABEL[code]} 미준비"]


# 대기 공정 (12/31, 14.14의 4-3): 착수 조건 글 시작 → 화면에 보이는 짧은 표시
WAIT_LABEL = {
    "디자인 컨펌": "디자인 대기",
    "출력(OP00)": "출력 대기",
    "수지판": "수지판 대기",
    "박·형압판": "박·형압판 대기",
    "목형": "목형 대기",
    "시트 자재": "원지 대기",
}


def wait_label(why: str) -> str | None:
    return next((label for key, label in WAIT_LABEL.items() if why.startswith(key)), None)


def waits(db: Session, wo: WorkOrder) -> list[str]:
    """이 작업이 기다리는 것 (「디자인 대기」 …). 시작한 작업·끝난 작업은 없음."""
    if wo.status not in ("waiting", "remake") or wo.piece_lot_id is not None:
        return []
    return [label for u in start_conditions(db, wo) if (label := wait_label(u)) is not None]


def _tell_ready(db: Session, job: Job, title: str, processes: Iterable[str]) -> None:
    """기다리던 것이 준비됨: 생산관리와 그 공정 팀장(출력은 출력실)에게 알린다."""
    ids = set(users_with_permission(db, "production.plan.edit", explicit=True))
    for code in processes:
        if code == PLATE:
            ids |= set(users_with_permission(db, "production.plate.edit", explicit=True))
        else:
            ids |= set(leads_of(db, code))
    if ids:
        notify.notify(
            db,
            "production.ready",
            f"{title}: {job.code}",
            body=f"{', '.join(ji.item.name for ji in job.items)}. 기다리던 것이 준비됐어요.",
            link=f"/production/jobs/{job.id}",
            entity="job",
            entity_id=job.id,
            user_ids=sorted(ids),
        )


def on_prep_ready(db: Session, job: Job, task_code: str) -> None:
    """목형·박·형압판·수지판 입고(또는 생략) → 기다리던 공정에 알림 (12/31)."""
    process = next((p for p, code in PREP_OF_PROCESS.items() if code == task_code), None)
    if process is None or job.status in JOB_ENDED:
        return
    if any(w.process_code == process and w.status == "waiting" for w in job.work_orders):
        _tell_ready(db, job, f"{PREP_LABEL[task_code].split('(')[0]} 준비됨", [process])


def on_design_ready(db: Session, design_id: int) -> None:
    """디자인 확정 → 그 Job의 품목이 모두 확정이면 출력·인쇄에 알림 (12/31)."""
    for job in db.scalars(
        select(Job)
        .join(JobItem, JobItem.job_id == Job.id)
        .where(JobItem.design_id == design_id, Job.status.notin_((*JOB_ENDED, "hold")))
        .order_by(Job.id)
    ).unique():
        if design_pending(job):
            continue
        codes = [
            w.process_code
            for w in job.work_orders
            if w.process_code in (PLATE, PRINT) and w.status == "waiting"
        ]
        if codes:
            _tell_ready(db, job, "디자인 확정", codes)


# ================================================================ 작업계획 (12/16)
#
# 생산관리가 출력을 뺀 사내 공정 작업지시를 근무조에 배정한다: 오늘 야간 · 내일 주간.
# 작성(planned) → 한 번에 확정(confirmed) → 현장 진행(running) → 완료(done).
# 기계·순서는 선택이고, 확정된 계획에 생산현장 공정 팀장이 정한다 (담당 공정만).
# 예정 시작 시각은 저장하지 않는다: 근무조 시작 + 같은 기계 앞 순서 작업 시간으로 계산.

NIGHT, DAY = "night", "day"


def slots(today: date | None = None) -> list[tuple[date, str]]:
    """계획할 수 있는 근무조: 오늘 야간, 내일 주간."""
    today = today or clock.today()
    return [(today, NIGHT), (today + timedelta(days=1), DAY)]


def slot_key(d: date, shift: str) -> str:
    return f"{d.isoformat()}:{shift}"


def parse_slot(value: str | None) -> tuple[date, str] | None:
    """'2026-12-16:night' → (날짜, 근무조). 비우면 None (미배정)."""
    if not value:
        return None
    d, _, shift = value.partition(":")
    try:
        day = date.fromisoformat(d)
    except ValueError:
        raise BusinessError("근무조를 다시 골라 주세요.") from None
    if shift not in SHIFTS:
        raise BusinessError("근무조를 다시 골라 주세요.")
    return day, shift


def slot_label(d: date, shift: str, today: date | None = None) -> str:
    today = today or clock.today()
    day = {today: "오늘", today + timedelta(days=1): "내일", today - timedelta(days=1): "어제"}.get(
        d, f"{d:%m/%d}"
    )
    return f"{day} {rules.SHIFT[shift]}"


def plan_processes(db: Session) -> list[Process]:
    """작업계획 대상 공정: 사내에서 하는 공정 (출력은 출력실이 인쇄 계획을 따라 한다)."""
    return list(
        db.scalars(
            select(Process)
            .where(
                Process.code != PLATE,
                Process.inhouse_capable.is_(True),
                Process.is_active.is_(True),
            )
            .order_by(Process.sort_order, Process.code)
        )
    )


def _shift_time(db: Session, process_code: str, shift: str) -> time:
    proc = db.get(Process, process_code)
    own = (proc.night_start if shift == NIGHT else proc.day_start) if proc else None
    default = setting.SHIFT_NIGHT_START if shift == NIGHT else setting.SHIFT_DAY_START
    return time.fromisoformat(own or setting.get(db, default))


def shift_start(db: Session, process_code: str, d: date, shift: str) -> datetime:
    return datetime.combine(d, _shift_time(db, process_code, shift), tzinfo=clock.local_tz())


def shift_minutes(db: Session, process_code: str) -> int:
    proc = db.get(Process, process_code)
    return 60 * ((proc.shift_hours if proc else None) or setting.get(db, setting.SHIFT_HOURS))


def equipments(db: Session, process_code: str) -> list[Equipment]:
    return list(
        db.scalars(
            select(Equipment)
            .where(Equipment.process_code == process_code, Equipment.is_active.is_(True))
            .order_by(Equipment.code)
        )
    )


def printers(db: Session) -> list[Equipment]:
    return equipments(db, PRINT)


def est_minutes(db: Session, wo: WorkOrder, eq: Equipment | None) -> int | None:
    """예상 작업 시간. 인쇄 = 전환 준비 + 투입 시트 ÷ 인쇄 속도 (설비 값 없으면 기본 속도).
    다른 공정은 설비에 시간당 처리량이 있을 때만 (없으면 모름)."""
    sph = eq.sheets_per_hour if eq else None
    if wo.process_code == PRINT:
        sph = sph or setting.get(db, setting.PRINT_SHEETS_PER_HOUR)
    if not sph:
        return None
    run = ceil_int(Decimal(wo.planned_qty) * 60 / Decimal(max(sph, 1)))
    return run + (setting.get(db, setting.MAKEREADY_MINUTES) if wo.process_code == PRINT else 0)


def blocked_reason(job: Job, *, tentative: bool = False) -> str | None:
    """인쇄 편성·확정 불가 (11.2): Job 보류, 디자인 컨펌 대기.
    tentative=True(작성)면 디자인 미확정 Job도 계획할 수 있고, 확정(confirm)은 컨펌 뒤 (v1.4 3.9).
    판배열은 목형실이 확정한 판 구성을 그대로 쓰므로 생산 쪽 관문이 아니다 (12/17)."""
    why = _job_blocked(job)
    if why:
        return why
    gate = design_gate(job)
    if gate and not tentative:
        return gate
    return None


def _job_blocked(job: Job) -> str | None:
    if job.status == "hold":
        return f"Job 보류 ({job.hold_reason or '사유 없음'})"
    if job.status == "cancelled":
        return "취소된 Job"
    if job.status == "closed":
        return "종료된 Job"  # split은 Split 뒤 품목별 공정이 남아 있을 수 있다 (12/23)
    return None


def plan_blocked(db: Session, wo: WorkOrder, *, tentative: bool = False) -> str | None:
    """작업계획 불가 사유. 인쇄는 디자인 컨펌까지, 다른 공정은 Job 상태만."""
    job = _job(db, wo)
    if wo.process_code == PRINT:
        return blocked_reason(job, tentative=tentative)
    return _job_blocked(job)


@dataclass
class Card:
    wo: WorkOrder
    job: Job
    plan: WorkPlan | None
    minutes: int | None
    signal: str  # rules.SIGNAL 키
    signal_date: date | None
    start: datetime | None = None
    end: datetime | None = None
    warnings: list[str] = field(default_factory=list)
    prev: str | None = None  # 앞 공정 상태 (예: "OP01 인쇄 진행")
    info: tuple[str, str] | None = None  # 톰슨: 목형 상태 (글, 칩 색)
    waits: list[str] = field(default_factory=list)  # 「디자인 대기」 … (12/31)
    plate_started: bool = False  # 인쇄: 판 출력을 시작함 (기계를 바꾸기 전에 확인)


def _signal(db: Session, wo: WorkOrder, job: Job, today: date) -> tuple[str, date | None]:
    if plan_blocked(db, wo, tentative=True):
        return "blocked", None
    return material.sheet_status(db, job, today)


def _prev(job: Job, wo: WorkOrder) -> str | None:
    before = [w for w in job.work_orders if w.routing_seq < wo.routing_seq and not w.piece_lot_id]
    if wo.piece_lot_id is not None:  # Split 뒤 개체 공정: 같은 개체의 앞 공정
        before = [
            w
            for w in job.work_orders
            if w.piece_lot_id == wo.piece_lot_id and w.routing_seq < wo.routing_seq
        ]
    w = before[-1] if before else None
    if w is None or w.status == "done":
        return None
    return f"{w.process_code} {w.process.name} {rules.WO_STATUS.get(w.status, w.status)}"


def _warnings(db: Session, card: Card, today: date) -> list[str]:
    out = []
    pd = card.plan.plan_date if card.plan else None
    if card.wo.process_code == PRINT:
        if design_pending(card.job):
            out.append("디자인 확정 전이라 작성만 돼요")
        for item, short in material.sheet_short(db, card.job):  # 덜 들어온 채 끝남 (12/22)
            out.append(f"{item.name} {short:,.0f}{item.base_unit} 덜 들어옴")
        if card.signal == "waiting":
            out.append("자재 회신 대기")
        elif card.signal == "late":
            out.append("자재 확약일 지남 (미입고)")
        elif card.signal == "confirmed" and pd and card.signal_date and pd < card.signal_date:
            out.append(f"자재 확약일({card.signal_date:%m/%d}) 전 계획")
    elif card.signal == "blocked":
        out.append(plan_blocked(db, card.wo) or "계획 불가")
    if card.prev:
        out.append(f"앞 공정: {card.prev}")
    if pd and card.job.due_date and pd > card.job.due_date:
        out.append("납기 뒤 계획")
    plan = card.plan
    if plan and plan.status in ACTIVE_PLAN and (plan.plan_date, plan.shift) < slots(today)[0]:
        out.append("지난 근무조 계획 (미완료): 다시 정해 주세요")
    return out


def _card(db: Session, wo: WorkOrder, plan: WorkPlan | None, today: date) -> Card:
    job = _job(db, wo)
    sig, sig_date = _signal(db, wo, job, today)
    eq = plan.equipment if plan else None
    prev = _prev(job, wo)
    if prev is None and job.parent_job_id is not None and _is_first(job, wo):
        from app.domain.production import lots  # 분할 납품 후공정 Lot: 모 Job 인쇄 (12/18)

        prev = lots.print_unmet(db, job)
    c = Card(wo, job, plan, est_minutes(db, wo, eq), sig, sig_date, prev=prev)
    c.warnings = _warnings(db, c, today)
    c.waits = [w for w in waits(db, wo) if w != "원지 대기"]  # 원지는 자재 신호로
    c.plate_started = wo.process_code == PRINT and plate_started(job)
    if wo.process_code == "OP05":
        from app.domain.production import tooling

        c.info = tooling.die_info(db, job)
    return c


def _plan(db: Session, wo: WorkOrder) -> WorkPlan | None:
    return db.scalar(select(WorkPlan).where(WorkPlan.work_order_id == wo.id))


# 작업계획 화면 필터 (12/16)
PLAN_VIEWS = {"": "전체", "ready": "편성 가능", "planned": "미확정", "confirmed": "확정"}


def plan_view(card: Card) -> str:
    """줄 구분: ready = 계획 없고 막힌 데 없음, planned = 작성(확정 전), confirmed = 확정 뒤,
    blocked = 계획 없고 계획 불가 (전체에만)."""
    if card.plan is None:
        return "blocked" if card.signal == "blocked" else "ready"
    return "planned" if card.plan.status == "planned" else "confirmed"


def plannable(db: Session, process_code: str | None = None) -> list[WorkOrder]:
    """계획할 작업: 생산 확정된 Job의 사내 작업지시 (출력 빼고), 아직 끝나지 않은 것. 납기순."""
    stmt = (
        select(WorkOrder)
        .join(Job)
        .where(
            WorkOrder.process_code != PLATE,
            WorkOrder.is_outsourced.is_(False),
            WorkOrder.status.in_(("waiting", "working")),
            job_live(),  # Split 뒤 품목별 공정도 (12/23)
        )
    )
    if process_code:
        stmt = stmt.where(WorkOrder.process_code == process_code)
    return list(
        db.scalars(stmt.order_by(Job.due_date.nulls_last(), Job.code, WorkOrder.code)).unique()
    )


def plan_rows(db: Session, process_code: str, today: date | None = None) -> list[Card]:
    today = today or clock.today()
    wos = plannable(db, process_code)
    plans = {
        p.work_order_id: p
        for p in db.scalars(
            select(WorkPlan).where(WorkPlan.work_order_id.in_([w.id for w in wos]))
        ).unique()
    }
    return [_card(db, wo, plans.get(wo.id), today) for wo in wos]


def unplanned_count(db: Session) -> int:
    """대메뉴 지표 '계획 대기': 계획이 없는 작업 (계획 불가 Job 빼고)."""
    planned = set(db.scalars(select(WorkPlan.work_order_id)))
    return sum(
        1
        for wo in plannable(db)
        if wo.id not in planned and not plan_blocked(db, wo, tentative=True)
    )


def group_plans(
    db: Session, d: date, shift: str, process_code: str, equipment_id: int | None
) -> list[WorkPlan]:
    """같은 근무조·공정·기계(미배정 포함)의 계획, 순서대로."""
    eq = (
        WorkPlan.equipment_id.is_(None)
        if equipment_id is None
        else WorkPlan.equipment_id == equipment_id
    )
    return list(
        db.scalars(
            select(WorkPlan)
            .join(WorkOrder, WorkOrder.id == WorkPlan.work_order_id)
            .where(
                WorkPlan.plan_date == d,
                WorkPlan.shift == shift,
                WorkOrder.process_code == process_code,
                eq,
            )
            .order_by(WorkPlan.seq, WorkPlan.id)
        ).unique()
    )


def _renumber(db: Session, plans: list[WorkPlan]) -> None:
    for i, p in enumerate(plans, start=1):
        p.seq = i
    db.flush()


def _append(db: Session, plan: WorkPlan) -> None:
    """근무조·기계가 바뀐 계획을 그 묶음 맨 뒤로."""
    wo = plan.work_order
    others = [
        p
        for p in group_plans(db, plan.plan_date, plan.shift, wo.process_code, plan.equipment_id)
        if p.id != plan.id
    ]
    _renumber(db, [*others, plan])


def plate_started(job: Job) -> bool:
    """판 출력을 시작했는지 (판형이 바뀌면 다시 출력해야 한다)."""
    wo = material.plate_wo(job)
    return (
        wo is not None
        and wo.status != "cancelled"
        and (wo.status != "waiting" or wo.started_at is not None)
    )


def _apply_press(db: Session, job: Job, eq: Equipment | None) -> list[str]:
    """인쇄기 판형 → 출력 세부 공정·판재 소요 (12/31, 가이드 2.2). 기계가 없거나 판형이 비면 판의
    판형. 이미 출력한 판과 판형이 달라지면 다시 출력으로 돌린다. 바뀐 내용을 돌려준다."""
    wo = material.plate_wo(job)
    if wo is None or wo.status == "cancelled":
        return []
    started = plate_started(job)
    press = eq.press if eq is not None else None
    if press is None:
        if started:
            return []
        press = md.press_of(db, job.layout)
    detail = md.plate_detail(db, press)
    if detail is None or wo.process_detail_id == detail.id:
        return []
    change = f"판형 {wo.detail.name if wo.detail else '미정'} → {detail.name}"
    wo.detail = detail
    for r in job.routing:
        if r.process_code == PLATE:
            r.detail = detail
    db.flush()
    audit.record(db, "press", "job", job.id, summary=f"{job.code} {change}")
    if wo.is_outsourced:
        return [f"{change}: 출력소에 알려 주세요"]
    if wo.status == "done":
        set_plate_status(db, wo, "remake", f"인쇄기 변경, {change}")
        return [f"{change}: 다시 출력을 요청했어요"]
    out = material.replan_plates(db, job)
    if started:
        ids = users_with_permission(db, "production.plate.edit", explicit=True)
        if ids:
            notify.notify(
                db, "plan.change", f"{change} {wo.code}", body="인쇄기가 바뀌었어요.",
                link="/production/plates", user_ids=ids,
            )  # fmt: skip
    return [change, *out]


def _check_equipment(db: Session, wo: WorkOrder, equipment_id: int | None) -> Equipment | None:
    if equipment_id is None:
        return None
    eq = db.get(Equipment, equipment_id)
    if eq is None or eq.process_code != wo.process_code:
        raise BusinessError(f"{wo.process_code} 공정의 기계를 골라 주세요.")
    return eq


# 인쇄 예정일이 정해지거나 바뀌면 (Job, 새 날짜) → 안내 문구. mes가 출력소 납기를 맞춘다.
PLAN_DATE_HOOKS: list[Callable[[Session, Job, date], list[str]]] = []


def set_plan(
    db: Session,
    wo: WorkOrder,
    slot: tuple[date, str] | None,
    equipment_id: int | None = None,
    today: date | None = None,
) -> list[str]:
    """생산관리: 근무조 배정 (오늘 야간·내일 주간, 비우면 빼기). 기계는 선택.
    확정된 계획의 근무조를 바꾸면 다시 작성 상태 (다시 확정해야 현장에 보인다).
    경고 목록을 돌려준다 (막지는 않음)."""
    today = today or clock.today()
    if wo.process_code == PLATE or wo.is_outsourced:
        raise BusinessError("출력·외주 작업지시는 작업계획에 넣지 않아요.")
    if slot is None:
        unplan(db, wo)
        return []
    if wo.status not in ("waiting", "working"):
        raise BusinessError("끝난 작업은 계획할 수 없어요.")
    plan = _plan(db, wo)
    same = plan is not None and (plan.plan_date, plan.shift) == slot
    if not same and slot not in slots(today):
        raise BusinessError("오늘 야간 또는 내일 주간으로 정해 주세요.")
    why = plan_blocked(db, wo, tentative=True)
    if why:
        raise BusinessError(f"계획할 수 없어요: {why}")
    eq = _check_equipment(db, wo, equipment_id)
    job = _job(db, wo)
    old = (plan.plan_date, plan.shift, plan.equipment_id) if plan else None
    if plan is None:
        plan = WorkPlan(
            work_order_id=wo.id, plan_date=slot[0], shift=slot[1], equipment_id=eq and eq.id
        )
        db.add(plan)
        db.flush()
        action = "plan"
    else:
        action = "move"
        plan.plan_date, plan.shift = slot
        plan.equipment_id = eq.id if eq else None
        if not same and plan.status == "confirmed":
            plan.status, plan.confirmed_at = "planned", None
        db.flush()
    db.refresh(plan)
    if old is None or old != (plan.plan_date, plan.shift, plan.equipment_id):
        _append(db, plan)
        if old is not None:
            _renumber(db, group_plans(db, old[0], old[1], wo.process_code, old[2]))
    notes: list[str] = []
    if wo.process_code == PRINT and (old is None or old[2] != plan.equipment_id):
        notes += _apply_press(db, job, eq)
    if wo.process_code == PRINT and (old is None or old[0] != plan.plan_date):
        for hook in PLAN_DATE_HOOKS:
            notes += hook(db, job, plan.plan_date)
    label = slot_label(plan.plan_date, plan.shift, today)
    audit.record(
        db,
        action,
        "work_plan",
        plan.id,
        summary=f"{wo.code} → {label}" + (f" {eq.label}" if eq else ""),
    )
    return [*_card(db, wo, plan, today).warnings, *notes]


def unplan(db: Session, wo: WorkOrder) -> None:
    plan = _plan(db, wo)
    if plan is None:
        return
    if plan.status not in ACTIVE_PLAN:
        raise BusinessError("진행 중이거나 끝난 작업은 계획을 뺄 수 없어요.")
    group = (plan.plan_date, plan.shift, wo.process_code, plan.equipment_id)
    db.delete(plan)
    db.flush()
    _renumber(db, group_plans(db, *group))
    audit.record(db, "unplan", "work_order", wo.id, summary=f"{wo.code} 작업계획 해제")


unplace = unplan  # 예전 이름 (보류·취소 처리에서)


def unplan_quiet(db: Session, wo: WorkOrder) -> bool:
    """작성·확정 계획이 있으면 뺀다 (작업처를 외주로 바꿀 때, 12/23). 뺐으면 True."""
    plan = _plan(db, wo)
    if plan is None or plan.status not in ACTIVE_PLAN:
        return False
    unplan(db, wo)
    return True


def confirm(db: Session, today: date | None = None) -> tuple[int, list[str]]:
    """작성한 계획(오늘 야간·내일 주간)을 한 번에 확정한다. 계획 불가 Job은 건너뛴다.
    확정되면 현장(공정 팀장)·출력 목록에 보인다."""
    today = today or clock.today()
    n, skipped = 0, []
    touched: set[str] = set()
    for p in db.scalars(
        select(WorkPlan)
        .where(WorkPlan.status == "planned")
        .order_by(WorkPlan.plan_date, WorkPlan.shift, WorkPlan.seq)
    ).unique():
        if (p.plan_date, p.shift) not in slots(today):
            skipped.append(f"{p.work_order.code}: 지난 근무조 (다시 정해 주세요)")
            continue
        why = plan_blocked(db, p.work_order)
        if why:
            skipped.append(f"{p.work_order.code}: {why}")
            continue
        p.status, p.confirmed_at = "confirmed", clock.now()
        touched.add(p.work_order.process_code)
        n += 1
    if n:
        audit.record(db, "confirm", "work_plan", None, summary=f"작업계획 {n}건 확정")
        _notify_leads(db, touched, n)
    return n, skipped


def leads_of(db: Session, process_code: str) -> list[int]:
    """그 공정을 맡은 공정 팀장 (기계 배정 권한 + 담당 공정)."""
    from app.core.auth.models import AppUser

    ids = users_with_permission(db, "production.equipment.assign", explicit=True)
    return [
        u.id
        for u in db.scalars(select(AppUser).where(AppUser.id.in_(ids)))
        if process_code in user_processes(u.process_codes)
    ]


def user_processes(value: str | None) -> list[str]:
    return [c.strip().upper() for c in (value or "").split(",") if c.strip()]


def _notify_leads(db: Session, processes: set[str], n: int) -> None:
    ids = sorted({i for code in processes for i in leads_of(db, code)})
    if ids:
        notify.notify(
            db,
            "plan.change",
            "작업계획 확정",
            body=f"{n}건. 기계·순서를 정해 주세요.",
            link="/production/assign",
            user_ids=ids,
        )


# ---------------------------------------------------------------- 기계 배정 (공정 팀장)


def assign_equipment(db: Session, plan: WorkPlan, equipment_id: int | None) -> list[str]:
    """확정된 계획의 기계 (비우면 미배정). 그 기계 묶음 맨 뒤로.
    판형이 바뀌면 그 내용을 돌려준다."""
    if plan.status not in ("confirmed", "running"):
        raise BusinessError("확정된 작업계획에만 기계를 정해요.")
    wo = plan.work_order
    eq = _check_equipment(db, wo, equipment_id)
    old = plan.equipment_id
    if old == (eq.id if eq else None):
        return []
    plan.equipment_id = eq.id if eq else None
    db.flush()
    _append(db, plan)
    _renumber(db, group_plans(db, plan.plan_date, plan.shift, wo.process_code, old))
    audit.record(
        db, "assign", "work_plan", plan.id, summary=f"{wo.code} → {eq.label if eq else '미배정'}"
    )
    return _apply_press(db, _job(db, wo), eq) if wo.process_code == PRINT else []


def move_plan(db: Session, plan: WorkPlan, delta: int) -> None:
    """같은 근무조·기계 안에서 순서를 앞(-1)·뒤(+1)로."""
    wo = plan.work_order
    group = group_plans(db, plan.plan_date, plan.shift, wo.process_code, plan.equipment_id)
    i = next(k for k, p in enumerate(group) if p.id == plan.id)
    j = i + (1 if delta > 0 else -1)
    if 0 <= j < len(group):
        group[i], group[j] = group[j], group[i]
        _renumber(db, group)


def timed(db: Session, plans: list[WorkPlan]) -> list[tuple[WorkPlan, datetime | None, int | None]]:
    """한 기계 묶음의 예정 시작 (근무조 시작 + 앞 순서 작업 시간). 시간을 모르면 그 뒤로는 None."""
    out: list[tuple[WorkPlan, datetime | None, int | None]] = []
    at: datetime | None = None
    for p in plans:
        if at is None and not out:
            at = shift_start(db, p.work_order.process_code, p.plan_date, p.shift)
        mins = est_minutes(db, p.work_order, p.equipment)
        out.append((p, at, mins))
        at = at + timedelta(minutes=mins) if at is not None and mins is not None else None
    return out


@dataclass
class MachineGroup:
    equipment: Equipment | None  # None = 미배정
    rows: list[tuple[WorkPlan, datetime | None, int | None]]
    minutes: int  # 시간을 아는 작업 합
    unknown: int  # 시간을 모르는 작업 수
    limit: int  # 근무 시간(분)

    @property
    def overtime(self) -> int:
        return max(0, self.minutes - self.limit) if self.equipment else 0


@dataclass
class ShiftView:
    d: date
    shift: str
    label: str
    process: Process
    groups: list[MachineGroup]


def assign_view(
    db: Session,
    process_codes: list[str],
    today: date | None = None,
    *,
    at: list[tuple[date, str]] | None = None,
    statuses: tuple[str, ...] = ("confirmed", "running", "done"),
) -> list[ShiftView]:
    """공정 팀장 화면: 담당 공정 × (오늘 야간·내일 주간)의 확정 계획, 기계별 묶음.
    at·statuses: 기계별 배정 현황판(12/23)은 고른 근무조 하나, 작성 중 계획까지."""
    today = today or clock.today()
    out = []
    for code in process_codes:
        proc = db.get(Process, code)
        if proc is None:
            continue
        machines = equipments(db, code)
        limit = shift_minutes(db, code)
        for d, shift in at or slots(today):
            groups = []
            for eq in [None, *machines]:
                plans = [
                    p
                    for p in group_plans(db, d, shift, code, eq.id if eq else None)
                    if p.status in statuses
                ]
                if eq is not None or plans:
                    rows: list[tuple[WorkPlan, datetime | None, int | None]] = (
                        timed(db, plans) if eq else [(p, None, None) for p in plans]
                    )
                    mins = sum(m or 0 for _, _, m in rows)
                    unknown = sum(1 for _, _, m in rows if m is None)
                    groups.append(MachineGroup(eq, rows, mins, unknown, limit))
            out.append(ShiftView(d, shift, slot_label(d, shift, today), proc, groups))
    return out


def plan_list(
    db: Session,
    start: date,
    end: date,
    *,
    process_code: str | None = None,
    status: str | None = None,
) -> list[WorkPlan]:
    """작업계획 목록 (12/23): 기간 안의 계획, 날짜·근무조(주간 → 야간)·공정·기계·순서순."""
    stmt = (
        select(WorkPlan)
        .join(WorkOrder, WorkOrder.id == WorkPlan.work_order_id)
        .where(WorkPlan.plan_date >= start, WorkPlan.plan_date <= end)
    )
    if process_code:
        stmt = stmt.where(WorkOrder.process_code == process_code)
    if status:
        stmt = stmt.where(WorkPlan.status == status)
    plans = list(db.scalars(stmt).unique())
    order = {DAY: 0, NIGHT: 1}
    return sorted(
        plans,
        key=lambda p: (
            p.plan_date,
            order.get(p.shift, 2),
            p.work_order.process_code,
            p.equipment.code if p.equipment else "",
            p.seq or 0,
            p.id,
        ),
    )


# ================================================================ 출력 작업 목록 (11.3)


@dataclass
class PlateRow:
    wo: WorkOrder  # OP00
    job: Job
    plan: WorkPlan  # 그 Job의 인쇄 작업계획
    print_start: datetime
    need_at: datetime
    material: str  # rules.SIGNAL 키
    preview: bool  # 작성(미확정) → 미리보기


def plate_list(db: Session, *, preview: bool = False) -> list[PlateRow]:
    """확정된 인쇄 작업계획의 OP00, 다시 출력 먼저 → 필요 시각순.
    preview=True면 작성 상태도 (흐리게).
    필요 시각 = 인쇄 예정 시작(근무조 시작 + 같은 기계 앞 순서) − 출력 리드타임."""
    today = clock.today()
    lead = timedelta(minutes=setting.get(db, setting.PLATE_LEAD_MINUTES))
    statuses = ("confirmed", "running", "planned") if preview else ("confirmed", "running")
    plans = list(
        db.scalars(
            select(WorkPlan)
            .join(WorkOrder, WorkOrder.id == WorkPlan.work_order_id)
            .where(
                WorkOrder.process_code == PRINT,
                WorkPlan.status.in_(statuses),
                WorkPlan.plan_date >= today - timedelta(days=7),
            )
            .order_by(WorkPlan.plan_date, WorkPlan.shift, WorkPlan.seq)
        ).unique()
    )
    starts: dict[int, datetime] = {}
    groups = {(p.plan_date, p.shift, p.equipment_id) for p in plans}
    for d, shift, eq_id in groups:
        group = group_plans(db, d, shift, PRINT, eq_id)
        if eq_id is None:  # 기계 미정: 근무조 시작
            for p in group:
                starts[p.id] = shift_start(db, PRINT, d, shift)
            continue
        for p, at, _ in timed(db, group):
            starts[p.id] = at or shift_start(db, PRINT, d, shift)
    rows: list[PlateRow] = []
    for p in plans:
        job = _job(db, p.work_order)
        plate = wo_of(job, PLATE)
        if plate is None or plate.status in ("done", "cancelled"):
            continue
        start = starts[p.id]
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


@dataclass
class PlateUse:
    """출력 실적 하나 = 쓴 판 (판형별 사용 개수, 가이드 2.4)."""

    res: WorkResult
    wo: WorkOrder
    job: Job
    again: bool  # 다시 출력
    # 실적에 남긴 판형. 없으면(옛 실적) None
    press: str | None


def plate_usage(db: Session, start: date, end: date) -> list[PlateUse]:
    """기간(끝날 포함) 안에 사내에서 출력한 판. 다시 출력한 판도 세고 외부 출력은 세지 않는다."""
    from app.domain.mes.models import WorkResult

    tz = clock.now().tzinfo
    lo = datetime.combine(start, time.min, tzinfo=tz)
    hi = datetime.combine(end + timedelta(days=1), time.min, tzinfo=tz)
    first = (
        select(func.min(WorkResult.id))
        .where(WorkResult.work_order_id == WorkOrder.id)
        .correlate(WorkOrder)
        .scalar_subquery()
    )
    rows = db.execute(
        select(WorkResult, WorkOrder, Job, WorkResult.id > first)
        .join(WorkOrder, WorkOrder.id == WorkResult.work_order_id)
        .join(Job, Job.id == WorkOrder.job_id)
        .where(
            WorkOrder.process_code == PLATE,
            WorkResult.partner_id.is_(None),
            WorkResult.ended_at >= lo,
            WorkResult.ended_at < hi,
        )
        .order_by(WorkResult.ended_at.desc(), WorkResult.id.desc())
    ).unique()
    return [PlateUse(r, w, j, again, r.press) for r, w, j, again in rows]


def set_plate_status(
    db: Session,
    wo: WorkOrder,
    status: str,
    note: str | None = None,
    plates: int | None = None,
) -> list[str]:
    """대기 → 출력 중 → 완료(인쇄기 전달) / 불량 다시 출력(목록 맨 위 긴급 추가, 11.5).
    완료하면 출력한 판 수(plates, 비우면 계획·다시 출력 판 수)로 실적을 남긴다: 사용 판재 차감,
    판형별 사용 개수, 판비 (12/31). 다시 출력은 다시 만드는 판 수(plates, 비우면 전체)만큼
    판재 소요를 더한다 (v1.4 3.10). 경고(재고 부족 등)를 돌려준다."""
    warnings: list[str] = []
    if wo.process_code != PLATE:
        raise BusinessError("출력 작업지시가 아니에요.")
    if status == "working":
        unmet = start_conditions(db, wo)
        if unmet:
            raise BusinessError("아직 출력을 시작할 수 없어요: " + ", ".join(unmet))
        wo.started_at = clock.now()
    elif status == "done":
        if wo.status not in ("working", "remake"):
            raise BusinessError("출력 중인 작업만 완료할 수 있어요.")
        from app.core.context import current_actor
        from app.domain.mes import service as mes

        n = plates if plates is not None else (wo.remake_plates or int(wo.planned_qty))
        if n <= 0:
            raise BusinessError("출력한 판 수를 넣어 주세요.")
        who = mes.Actor(user_id=current_actor().user_id)
        _, warnings = mes.record_result(db, wo, who, input_qty=Decimal(n), good_qty=Decimal(n))
        wo.urgent = False
    elif status == "remake":
        if wo.status != "done":
            raise BusinessError("완료된 판만 다시 출력할 수 있어요.")
        if not note:
            raise BusinessError("다시 출력 사유를 넣어 주세요 (예: 인쇄 중 판 불량).")
        job = _job(db, wo)
        n = plates or job.plates
        if n <= 0 or n > job.plates:
            raise BusinessError(f"다시 출력 판 수는 1~{job.plates}장이에요.")
        wo.urgent, wo.done_at, wo.remake_plates = True, None, n
        material.add_plate_requirement(db, job, n, f"다시 출력 {n}판: {note}")
        # 생산관리는 출력 작업 목록을 못 연다 → Job 화면으로 (12/23)
        _notify_planners(db, f"다시 출력 {wo.code}", note, f"/production/jobs/{job.id}")
        # 출력은 출력실 (12/16): 긴급 다시 출력을 출력 담당에게도 알린다
        planners = set(users_with_permission(db, "production.plan.edit"))
        ids = [
            i
            for i in users_with_permission(db, "production.plate.edit", explicit=True)
            if i not in planners
        ]
        if ids:
            notify.notify(
                db, "plan.change", f"긴급 다시 출력 {wo.code}", body=note,
                link="/production/plates", user_ids=ids,
            )  # fmt: skip
    elif status != "waiting":
        raise BusinessError("알 수 없는 상태예요.")
    wo.status = status
    wo.note = note or wo.note
    audit.record(db, status, "work_order", wo.id, summary=f"{wo.code} {note or ''}".strip())
    return warnings


def _notify_planners(db: Session, title: str, body: str | None, link: str) -> None:
    ids = users_with_permission(db, "production.plan.edit")
    if ids:
        notify.notify(db, "plan.change", title, body=body, link=link, user_ids=ids)


# ================================================================ 디자인 컨펌 기한 (v1.4 3.6)


@dataclass
class DesignDue:
    job: Job
    items: list[str]  # 컨펌 전 품목 코드
    plan_due: date | None  # 인쇄 시작 − 출력 리드타임 − 출력 준비 기간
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
            start = shift_start(db, PRINT, plan.plan_date, plan.shift) - plate_lead - prep_lead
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
            body=f"컨펌 전 {', '.join(r.items)}. 늦어지면 출력·인쇄 일정이 밀려요.",
            link=f"/sales/orders/{r.order.id}",
            entity="job",
            entity_id=r.job.id,
            user_ids=sorted(ids),
        )
        n += 1
    return n


# ================================================================ 변경 처리 (11.5)


def plate_started_lines(db: Session, lines: list[SalesOrderLine]) -> set[int]:
    """디자인 변경 때 보류할 라인: 그 Job이 출력(없으면 인쇄)을 시작했는지 (v1.4 3.6 7.8)."""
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


def on_design_attached(db: Session, lines: list[SalesOrderLine]) -> None:
    """디자인 전에 생산 확인한 라인에 컨펌된 디자인이 붙으면 Job 품목에도 붙인다 (12/31, 4-2)."""
    ids = [ln.id for ln in lines]
    for ji in db.scalars(select(JobItem).where(JobItem.order_line_id.in_(ids))):
        job = db.get(Job, ji.job_id)
        if ji.design_id is None and job is not None and job.status not in JOB_ENDED:
            ji.design = ji.order_line.design
            material.refresh_job_dates(db, job)


def on_design_swap(db: Session, lines: list[SalesOrderLine], why: str) -> None:
    """출력 전 디자인 변경: Job 보류 없이 디자인 버전만 바꾼다 (판 구성·판배열은 그대로).
    새 버전이 컨펌될 때까지 출력·편성 확정은 관문에서 막힌다."""
    job_ids = set(
        db.scalars(select(JobItem.job_id).where(JobItem.order_line_id.in_([ln.id for ln in lines])))
    )
    for job_id in job_ids:
        job = db.get(Job, job_id)
        if job is None or job.status in JOB_ENDED:
            continue
        for ji in job.items:
            ji.design = ji.order_line.design
        material.refresh_job_dates(db, job)
        printing = wo_of(job, PRINT)
        plan = _plan(db, printing) if printing else None
        if plan is not None and plan.status in ACTIVE_PLAN:
            if plan.status == "confirmed":
                plan.status, plan.confirmed_at = "planned", None  # 재컨펌 뒤 다시 확정
            _notify_planners(
                db,
                f"디자인 변경 {job.code}",
                f"{why}: 재컨펌 전까지 가편성",
                "/production/plan",
            )
        audit.record(db, "design_swap", "job", job.id, summary=f"{job.code} {why}")


def on_line_hold(db: Session, lines: list[SalesOrderLine], held: bool) -> None:
    """디자인 변경으로 발주서 라인 보류 → Job 보류·편성
    해제·출력한 판 폐기. 해제되면 다시 준비 중."""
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
                    wo.status, wo.note = "waiting", "판 폐기 (디자인 변경, 다시 출력 필요)"
            if removed:
                _notify_planners(
                    db,
                    f"편성 해제 {job.code}",
                    f"디자인 변경으로 Job 보류: {', '.join(removed)}",
                    "/production/plan",
                )
        elif job.status == "hold":
            job.status, job.hold_reason = "preparing", None
            for ji in job.items:  # 재컨펌된 디자인 버전으로
                ji.design_id = ji.order_line.design_id
            material.refresh_job_dates(db, job)
        audit.record(db, "hold" if held else "release", "job", job.id, summary=job.code)


def cancel_job(db: Session, job: Job, reason: str | None) -> list[str]:
    """발주서 취소 → Job 취소: 편성 해제, 남은 작업지시
    취소, 출력한 판 폐기 (손실 원가, 12.1)."""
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
    job.status, job.hold_reason = "cancelled", reason or "발주서 취소"
    job.cancelled_at = clock.now()
    if removed:
        body = f"발주서 취소로 Job 취소: {', '.join(removed)}"
        _notify_planners(db, f"편성 해제 {job.code}", body, "/production/plan")
    audit.record(db, "cancel", "job", job.id, summary=f"{job.code} {reason or ''}".strip())
    return [f"판 폐기 {c} (손실 원가)" for c in scrapped]


def plans_behind_material(db: Session, jobs: list[Job]) -> list[WorkPlan]:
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


def notify_material_change(db: Session, jobs: list[Job]) -> list[WorkPlan]:
    hit = plans_behind_material(db, jobs)
    if hit:
        _notify_planners(
            db,
            "자재 일정 변경: 인쇄 작업계획 확인",
            ", ".join(f"{p.work_order.code} {p.plan_date:%m/%d}" for p in hit),
            "/production/plan",
        )
    return hit
