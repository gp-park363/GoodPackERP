"""생산 진행 현황 (12/23): 생산으로 내려온 Job마다 공정 순서대로 지금 상태를 한 줄로 본다.

- 한 줄 = Job (진행 중: planning.job_live). 칸 = 그 Job의 작업지시를 라우팅 순서대로.
  Split 뒤 품목별(개체 Lot) 작업지시는 공정마다 한 칸으로 묶는다 (Lot 2/3 완료).
- 칸 상태: 완료 / 작업 중 / 착수 대기(앞 공정이 끝남) / 막힘(보류·착수 조건) / 아직.
- 같은 줄에 제품 주요 사양(박스 규격·인쇄)과 공정 비고(품목 라우팅 비고 + 작업지시 비고).
- 저장하지 않고 지금 데이터에서 계산한다 (전사 진행 현황과 같은 방식).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal

from sqlalchemy import func, or_, select, tuple_
from sqlalchemy.orm import Session

from app.core import audit, clock
from app.core.errors import BusinessError
from app.domain.masterdata import tools
from app.domain.masterdata.models import Customer, Item, RoutingLine
from app.domain.masterdata.service import blank_size_text, box_size_text, print_text
from app.domain.mes import rules as mes_rules
from app.domain.mes.models import OutsourceOrder, PieceLot, WorkResult
from app.domain.production import planning, rules, tooling
from app.domain.production.models import Job, JobItem, WorkOrder, WorkPlan
from app.domain.sales.models import SalesOrder

State = Literal["todo", "ready", "doing", "done", "blocked"]
STATE_LABEL: dict[str, str] = {
    "todo": "아직",
    "ready": "착수 대기",
    "doing": "작업 중",
    "done": "완료",
    "blocked": "막힘",
}
STATE_CHIP = {
    "todo": "chip-grey",
    "ready": "chip-blue",
    "doing": "chip-blue",
    "done": "chip-green",
    "blocked": "chip-red",
}
NOTE_MAX = 500

# 착수 조건 중 생산관리가 할 일(계획 확정·앞 공정)은 막힘이 아니라 착수 대기로 본다
_OWN_TURN = ("작업계획", "소부(OP00) 미완료")


@dataclass
class Line:
    """작업지시 한 줄 (패널 공정 표)."""

    wo: WorkOrder
    state: State
    text: str = ""
    good: Decimal | None = None  # 실적 양품 합계
    plan: WorkPlan | None = None
    os: OutsourceOrder | None = None
    item_note: str | None = None  # 품목 라우팅 비고 (기준정보)
    piece: PieceLot | None = None


@dataclass
class Step:
    """띠 한 칸: Split 전 작업지시 하나, 또는 Split 뒤 같은 공정 작업지시 묶음."""

    process_code: str
    name: str
    lines: list[Line]
    state: State = "todo"
    text: str = ""

    @property
    def outsourced(self) -> bool:
        return all(ln.wo.is_outsourced for ln in self.lines)

    @property
    def partners(self) -> list[str]:
        """외주처 이름 (Split 뒤 Lot마다 다르면 여럿, 외주처 미정은 뺀다)."""
        names = [ln.wo.partner.name for ln in self.lines if ln.wo.is_outsourced and ln.wo.partner]
        return list(dict.fromkeys(names))

    @property
    def partner_text(self) -> str:
        """칸 아래 외주 표시: 「외주 A코팅」, 외주처가 둘 이상이면 「외주 A코팅 외 1」."""
        if not any(ln.wo.is_outsourced for ln in self.lines):
            return ""
        p = self.partners
        if not p:
            return "외주 (외주처 미정)"
        return "외주 " + p[0] + (f" 외 {len(p) - 1}" if len(p) > 1 else "")

    @property
    def notes(self) -> list[str]:
        """품목 비고 → 작업 비고 순, 같은 글은 한 번."""
        out: list[str] = []
        for ln in self.lines:
            for n in (ln.item_note, ln.wo.note):
                if n and n.strip() and n.strip() not in out:
                    out.append(n.strip())
        return out

    @property
    def active(self) -> bool:
        return self.state in ("ready", "doing", "blocked")


@dataclass
class Spec:
    item: Item
    qty: Decimal
    box: str
    printing: str
    blank: str = ""  # 칼선(칼사이즈) 장×폭 mm


@dataclass
class Die:
    """판 구성의 목형: 관리번호(없으면 자산 코드), 목형이 아직 없으면 상태 글."""

    text: str
    tone: str  # 칩 색
    name: str = ""


@dataclass
class JobRow:
    job: Job
    steps: list[Step]
    specs: list[Spec]
    die: Die | None = None

    @property
    def url(self) -> str:
        return f"/production/progress/{self.job.id}"

    @property
    def now(self) -> list[Step]:
        return [s for s in self.steps if s.active]

    @property
    def blocked(self) -> bool:
        return self.job.status == "hold" or any(s.state == "blocked" for s in self.steps)

    @property
    def done(self) -> bool:
        return bool(self.steps) and all(s.state == "done" for s in self.steps)

    @property
    def d_day(self) -> int | None:
        due = self.job.due_date
        return (due - clock.today()).days if due else None

    @property
    def late(self) -> bool:
        """납기 지남, 또는 예상 완료가 납기보다 늦음 (Job 납기 위험과 같은 기준)."""
        j = self.job
        if self.done or j.due_date is None:
            return False
        if j.due_date < clock.today():
            return True
        return bool(j.expected_done and j.expected_done > j.due_date)

    @property
    def doing_count(self) -> tuple[int, int]:
        """(끝난 칸, 전체 칸)"""
        return sum(1 for s in self.steps if s.state == "done"), len(self.steps)


# ------------------------------------------------------------------ 계산


@dataclass
class _Data:
    good: dict[int, Decimal]
    plans: dict[int, WorkPlan]
    os: dict[int, OutsourceOrder]
    notes: dict[tuple[int, int], str]
    pieces: dict[int, PieceLot]


def _main_item_id(job: Job) -> int | None:
    """Split 전 공통 라우팅을 가져온 품목 (Job 확정 때 첫 품목, production.service)."""
    return job.items[0].item_id if job.items else None


def _load(db: Session, jobs: list[Job]) -> _Data:
    wos = [w for j in jobs for w in j.work_orders]
    ids = [w.id for w in wos]
    if not ids:
        return _Data({}, {}, {}, {}, {})
    good = dict(
        db.execute(
            select(WorkResult.work_order_id, func.sum(WorkResult.good_qty))
            .where(WorkResult.work_order_id.in_(ids))
            .group_by(WorkResult.work_order_id)
        ).all()
    )
    plans = {
        p.work_order_id: p
        for p in db.scalars(select(WorkPlan).where(WorkPlan.work_order_id.in_(ids))).unique()
    }
    os = {
        o.work_order_id: o
        for o in db.scalars(
            select(OutsourceOrder).where(
                OutsourceOrder.work_order_id.in_(ids), OutsourceOrder.status != "cancelled"
            )
        ).unique()
    }
    piece_ids = {w.piece_lot_id for w in wos if w.piece_lot_id}
    pieces = (
        {p.id: p for p in db.scalars(select(PieceLot).where(PieceLot.id.in_(piece_ids))).unique()}
        if piece_ids
        else {}
    )
    # 품목 라우팅 비고: Split 전 = 공통 라우팅 품목, Split 뒤 = 그 개체 Lot 품목
    keys: set[tuple[int, int]] = set()
    for j in jobs:
        main = _main_item_id(j)
        for w in j.work_orders:
            item_id = pieces[w.piece_lot_id].item_id if w.piece_lot_id else main
            if item_id:
                keys.add((item_id, w.routing_seq))
    notes = (
        {
            (r.item_id, r.seq): r.note or ""
            for r in db.scalars(
                select(RoutingLine).where(
                    tuple_(RoutingLine.item_id, RoutingLine.seq).in_(keys),
                    RoutingLine.note.is_not(None),
                    RoutingLine.note != "",
                )
            ).unique()
        }
        if keys
        else {}
    )
    return _Data(good, plans, os, notes, pieces)


def _plan_text(p: WorkPlan) -> str:
    return f"{p.plan_date.strftime('%m/%d')} {rules.SHIFT[p.shift]} {rules.PLAN_STATUS[p.status]}"


def _num(v: Decimal | int) -> str:
    return f"{int(v):,}"


def _line_state(
    db: Session, job: Job, wo: WorkOrder, prev_done: bool, data: _Data
) -> tuple[State, str]:
    """작업지시 하나의 상태와 짧은 글."""
    if wo.status == "done":
        return "done", ""
    good = data.good.get(wo.id)
    os = data.os.get(wo.id)
    if wo.status in ("working", "remake"):
        if wo.status == "remake":
            return "doing", "재소부"
        if wo.is_outsourced:
            return "doing", f"외주 {mes_rules.OS_STATUS.get(os.status, '') if os else ''}".strip()
        return "doing", f"{_num(good or 0)}/{_num(wo.planned_qty)}"
    if not prev_done:
        return "todo", ""
    if job.status == "hold":
        return "blocked", "Job 보류"
    unmet = planning.start_conditions(db, wo)
    hard = [u for u in unmet if not any(k in u for k in _OWN_TURN)]
    if hard:
        return "blocked", hard[0]
    if wo.is_outsourced:
        if os is None:
            return "ready", "외주 발주 없음"
        if os.status == "draft":
            return "ready", "외주 발주 전"
        return "ready", f"외주 {mes_rules.OS_STATUS.get(os.status, os.status)}"
    if good:  # 나눠 넣은 실적이 있는데 아직 작업 중이 아닐 때 (중간 실적)
        return "doing", f"{_num(good)}/{_num(wo.planned_qty)}"
    plan = data.plans.get(wo.id)
    if plan:
        return "ready", _plan_text(plan)
    if unmet:
        return "ready", unmet[0]
    return "ready", "계획 전" if wo.process_code != planning.PLATE else "출력실 차례"


def _steps(db: Session, job: Job, data: _Data) -> list[Step]:
    wos = [w for w in job.work_orders if w.status != "cancelled"]
    main = _main_item_id(job)
    pre = sorted((w for w in wos if w.piece_lot_id is None), key=lambda w: w.routing_seq)
    post = [w for w in wos if w.piece_lot_id is not None]
    steps: list[Step] = []
    prev_done = True
    for w in pre:
        state, text = _line_state(db, job, w, prev_done, data)
        ln = Line(
            w,
            state,
            text,
            data.good.get(w.id),
            data.plans.get(w.id),
            data.os.get(w.id),
            data.notes.get((main, w.routing_seq)) if main else None,
        )
        name = w.process.name + (
            f" · {w.detail.name}" if w.detail and not w.detail.is_default else ""
        )
        steps.append(Step(w.process_code, name, [ln], state, text))
        prev_done = prev_done and state == "done"
    # Split 뒤: 개체 Lot마다 앞 공정이 끝났는지 따로 본다
    by_piece: dict[int, list[WorkOrder]] = defaultdict(list)
    for w in sorted(post, key=lambda w: w.routing_seq):
        by_piece[w.piece_lot_id or 0].append(w)
    lines: dict[str, list[Line]] = {}
    order: dict[str, int] = {}
    for pid, chain in by_piece.items():
        piece = data.pieces.get(pid)
        done_before = prev_done
        for w in chain:
            state, text = _line_state(db, job, w, done_before, data)
            note = data.notes.get((piece.item_id, w.routing_seq)) if piece else None
            ln = Line(
                w, state, text, data.good.get(w.id), data.plans.get(w.id), data.os.get(w.id),
                note, piece,
            )  # fmt: skip
            lines.setdefault(w.process_code, []).append(ln)
            order[w.process_code] = min(order.get(w.process_code, w.routing_seq), w.routing_seq)
            done_before = done_before and state == "done"
    for code in sorted(lines, key=lambda c: order[c]):
        group = lines[code]
        steps.append(Step(code, group[0].wo.process.name, group, *_group_state(group)))
    return steps


def _group_state(group: list[Line]) -> tuple[State, str]:
    n = len(group)
    done = sum(1 for ln in group if ln.state == "done")
    lot = f"Lot {done}/{n} 완료"
    if done == n:
        return "done", ""
    blocked = next((ln for ln in group if ln.state == "blocked"), None)
    if blocked:
        return "blocked", blocked.text
    if done or any(ln.state == "doing" for ln in group):
        return "doing", lot
    if any(ln.state == "ready" for ln in group):
        return "ready", lot if n > 1 else group[0].text
    return "todo", ""


def _specs(job: Job) -> list[Spec]:
    """수주 품목(구성품 빼고), 없으면 전부. 생산 화면 job_products와 같은 순서."""
    items = [ji for ji in job.items if ji.demand_kind == "order"] or list(job.items)
    return [
        Spec(
            ji.item,
            ji.required_qty,
            box_size_text(ji.item),
            print_text(ji.item),
            blank_size_text(ji.item),
        )
        for ji in items
    ]


def _die(db: Session, job: Job) -> Die | None:
    """목형 관리번호 (목형은 판 구성마다, 목형실 관리). 톰슨 공정이 없으면 없음."""
    asset = tools.tool(db, job.layout_id, "MD")
    if asset is not None:
        return Die(asset.mgmt_no or asset.code, "green", asset.name)
    info = tooling.die_info(db, job)
    if info is None:
        return None
    text, tone = info
    return Die(text.removeprefix("목형 "), tone)


def rows_of(db: Session, jobs: list[Job]) -> list[JobRow]:
    data = _load(db, jobs)
    return [JobRow(j, _steps(db, j, data), _specs(j), _die(db, j)) for j in jobs]


# ------------------------------------------------------------------ 목록


@dataclass
class Filter:
    q: str = ""
    customer_id: int | None = None
    process: str = ""  # 지금 공정 (진행 중·착수 대기·막힘 칸)
    blocked: bool = False  # 막힘·지연만
    sort: str = "due"  # due 납기순 / customer 고객별


SORTS = {"due": "납기순", "customer": "고객별"}


def board(db: Session, f: Filter, limit: int = 300) -> list[JobRow]:
    stmt = select(Job).join(SalesOrder).where(planning.job_live())
    if f.customer_id:
        stmt = stmt.where(SalesOrder.customer_id == f.customer_id)
    if f.q:
        like = f"%{f.q}%"
        by_item = (
            select(JobItem.job_id)
            .join(Item, Item.id == JobItem.item_id)
            .where(or_(Item.name.ilike(like), Item.code.ilike(like)))
        )
        by_customer = select(Customer.id).where(Customer.name.ilike(like))
        stmt = stmt.where(
            or_(
                Job.code.ilike(like),
                SalesOrder.code.ilike(like),
                SalesOrder.customer_po.ilike(like),
                SalesOrder.customer_id.in_(by_customer),
                Job.id.in_(by_item),
            )
        )
    jobs = list(
        db.scalars(stmt.order_by(Job.due_date.nulls_last(), Job.code).limit(limit)).unique()
    )
    rows = rows_of(db, jobs)
    if f.process:
        rows = [r for r in rows if any(s.process_code == f.process for s in r.now)]
    if f.blocked:
        rows = [r for r in rows if r.blocked or r.late]
    return rows


@dataclass
class Group:
    customer: Customer
    rows: list[JobRow] = field(default_factory=list)

    @property
    def blocked(self) -> int:
        return sum(1 for r in self.rows if r.blocked or r.late)


def by_customer(rows: list[JobRow]) -> list[Group]:
    groups: dict[int, Group] = {}
    for r in rows:
        c = r.job.order.customer
        groups.setdefault(c.id, Group(c)).rows.append(r)
    return sorted(groups.values(), key=lambda g: g.customer.name)


@dataclass
class Summary:
    total: int
    blocked: int
    late: int
    week: int  # 7일 안 납기


def summary(rows: list[JobRow]) -> Summary:
    return Summary(
        len(rows),
        sum(1 for r in rows if r.blocked),
        sum(1 for r in rows if r.late),
        sum(1 for r in rows if r.d_day is not None and 0 <= r.d_day <= 7),
    )


def process_counts(rows: list[JobRow]) -> dict[str, int]:
    """공정별 지금 차례 Job 수 (필터 칸 옆 숫자)."""
    out: dict[str, int] = defaultdict(int)
    for r in rows:
        for code in {s.process_code for s in r.now}:
            out[code] += 1
    return dict(out)


def row_of(db: Session, job: Job) -> JobRow:
    return rows_of(db, [job])[0]


# ------------------------------------------------------------------ 비고


def set_note(db: Session, job: Job, wo: WorkOrder, note: str) -> None:
    """작업지시 비고 (생산관리). 실적 화면·작업지시 목록·소부 목록에도 보인다."""
    if wo.job_id != job.id:
        raise BusinessError("이 Job의 작업지시가 아니에요.")
    note = (note or "").strip()
    if len(note) > NOTE_MAX:
        raise BusinessError(f"비고는 {NOTE_MAX}자까지예요.")
    before = wo.note
    if (before or "") == note:
        return
    wo.note = note or None
    audit.record(
        db,
        "update",
        "work_order",
        wo.id,
        before={"note": before},
        after={"note": wo.note},
        summary=f"{wo.code} 비고",
    )
