"""전사 진행 현황 (plan/old/전사 진행 현황 화면 검토.md, 12/18 결정).

- 한 줄 = 고객 발주 건. 고객 발주 전에는 견적 건, 견적 없이 받은 디자인 의뢰는 의뢰 건이 한 줄이다.
- 칸 7개(견적·디자인·목형·고객 발주·자재·생산·출하)는 저장하지 않고 지금 데이터에서 계산한다.
- 소통은 진행 기록(activity_log)을 쓴다. 한 줄에 이어진 문서들의 기록을 합쳐 보인다.
- 지연 기준(납기 며칠 전까지 끝낼지)은 운영 설정이다.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import or_, select, tuple_
from sqlalchemy.orm import Session

from app.core import clock, setting
from app.core.activity import ActivityLog
from app.core.auth.models import AppUser
from app.domain.board.models import BoardPost
from app.domain.costing.models import MonthClose
from app.domain.costing.period import month_of
from app.domain.masterdata import permissions as md_perm
from app.domain.masterdata import tools
from app.domain.masterdata.models import Dieline, Layout
from app.domain.material import permissions as mat_perm
from app.domain.material import rules as mat_rules
from app.domain.material import service as mat_svc
from app.domain.material.models import PurchaseOrder, PurchaseOrderLine, Requirement
from app.domain.mes.models import OutsourceOrder
from app.domain.production import die
from app.domain.production import permissions as prod_perm
from app.domain.production.models import Job, PrepTask, WorkOrder
from app.domain.sales import permissions as sales_perm
from app.domain.sales import rules as sales_rules
from app.domain.sales import service as sales_svc
from app.domain.sales.models import (
    Design,
    DesignRequest,
    DesignRequestItem,
    Quote,
    SalesOrder,
    SalesOrderLine,
)
from app.domain.shipping import permissions as ship_perm
from app.domain.shipping.models import Shipment

# ------------------------------------------------------------------ 설정 (12/18: 안대로, 설정 가능)

STAGE_DAYS: setting.SettingDef[dict[str, int]] = setting.define(
    "progress.stage_days",
    dict[str, int],
    {"design": 14, "die": 10, "order": 7, "material": 5, "production": 1, "ship": 0},
    "진행 현황 지연 기준: 단계마다 납기 며칠 전까지 끝나야 하는가",
    "12/18 기본안 (전사 진행 현황 검토 5장)",
)
WARN_DAYS: setting.SettingDef[int] = setting.define(
    "progress.warn_days",
    int,
    3,
    "진행 현황: 단계 기한이 며칠 남으면 주황으로 미리 알릴까",
    "12/18 기본안",
)

# ------------------------------------------------------------------ 단계·부서

Stage = Literal["quote", "design", "die", "order", "material", "production", "ship"]
STAGES: dict[str, str] = {
    "quote": "견적",
    "design": "디자인",
    "die": "목형",
    "order": "고객 발주",
    "material": "자재",
    "production": "생산",
    "ship": "출하",
}


@dataclass(frozen=True)
class Dept:
    label: str
    perms: tuple[str, ...]  # 이 중 하나가 있으면 그 부서 차례를 '내 차례'로 본다


DEPTS: dict[str, Dept] = {
    "sales": Dept("영업", (sales_perm.QUOTE_EDIT, sales_perm.ORDER_EDIT, sales_perm.ORDER_CONFIRM)),
    "design": Dept("디자인실", (sales_perm.DESIGN_EDIT, sales_perm.REQUEST_ACCEPT)),
    "die": Dept("목형실", (md_perm.LAYOUT_EDIT, prod_perm.DIE_ORDER)),
    "purchase": Dept("구매", (mat_perm.ORDER_EDIT, mat_perm.SHEET_ORDER)),
    "production": Dept("생산관리", (prod_perm.PLAN_EDIT,)),
    "shipping": Dept("출하", (ship_perm.EDIT,)),
}
STAGE_DEPT: dict[str, str] = {
    "quote": "sales",
    "design": "design",
    "die": "die",
    "order": "sales",
    "material": "purchase",
    "production": "production",
    "ship": "shipping",
}

State = Literal["na", "todo", "doing", "done", "blocked"]
STATE_LABEL = {
    "na": "해당 없음",
    "todo": "아직",
    "doing": "진행 중",
    "done": "완료",
    "blocked": "막힘",
}


@dataclass
class Cell:
    stage: str
    state: State = "todo"
    text: str = ""  # 칸 아래 짧은 글 (예: 시안 컨펌 대기, 공정 3/7)
    url: str | None = None  # 그 단계 원래 화면
    late: Literal["", "warn", "late"] = ""
    deadline: date | None = None  # 단계 기한 (납기 − 설정 일수)
    todo: str = ""  # 할 일 (무엇을·어디서), 진행 중·막힘일 때
    owner: str | None = (
        None  # 지금 차례 부서 (DEPTS 키). 없으면 단계 담당 (예: 시안 컨펌 대기 = 영업)
    )

    @property
    def label(self) -> str:
        return STAGES[self.stage]

    @property
    def dept_key(self) -> str:
        return self.owner or STAGE_DEPT[self.stage]

    @property
    def dept(self) -> str:
        return DEPTS[self.dept_key].label

    @property
    def active(self) -> bool:
        return self.state in ("doing", "blocked")


Kind = Literal["order", "quote", "request"]
KIND_LABEL = {"order": "고객 발주", "quote": "견적", "request": "의뢰"}


@dataclass
class Row:
    kind: Kind
    obj: Any  # SalesOrder / Quote / DesignRequest
    customer: Any
    code: str
    products: list[Any]  # Item
    due: date | None
    owner: AppUser | None  # 영업 담당 = 작성자
    cells: list[Cell]
    closed: bool = False  # 실주·취소
    finished_on: date | None = None  # 출하 완료일 (마지막 출하)
    locked: bool = False  # 출하 완료 달이 마감 잠금됨
    qtys: list[Decimal] = field(
        default_factory=list
    )  # 고객 발주 수량 (products와 같은 순서, 고객 발주 건만)

    @property
    def key(self) -> str:
        return f"{self.kind}-{self.obj.id}"

    @property
    def url(self) -> str:
        return f"/progress/{self.key}"

    @property
    def doc_url(self) -> str:
        return {
            "order": "/sales/orders/{}",
            "quote": "/sales/quotes/{}",
            "request": "/sales/requests/{}",
        }[self.kind].format(self.obj.id)

    @property
    def lines(self) -> list[tuple[Any, Decimal | None]]:
        """(제품, 고객 발주 수량) — 수량은 고객 발주 건만 있다"""
        return [
            (it, self.qtys[i] if i < len(self.qtys) else None) for i, it in enumerate(self.products)
        ]

    @property
    def done(self) -> bool:
        return all(c.state in ("done", "na") for c in self.cells)

    @property
    def blocked(self) -> bool:
        return any(c.state == "blocked" for c in self.cells)

    @property
    def late(self) -> str:
        if any(c.late == "late" for c in self.cells):
            return "late"
        return "warn" if any(c.late == "warn" for c in self.cells) else ""

    @property
    def now(self) -> list[Cell]:
        """지금 차례: 진행 중·막힌 칸 (견적·디자인은 병렬이라 여럿일 수 있다)."""
        return [c for c in self.cells if c.active]

    @property
    def now_depts(self) -> list[str]:
        return list(dict.fromkeys(c.dept_key for c in self.now))

    @property
    def d_day(self) -> int | None:
        return (self.due - clock.today()).days if self.due else None


# ------------------------------------------------------------------ 칸 계산


def _cells() -> dict[str, Cell]:
    return {s: Cell(s) for s in STAGES}


def _design_text(designs: list[Design]) -> str:
    """디자인 작업들 중 가장 앞선 단계를 한 줄로."""
    waiting = [d for d in designs if d.status in sales_rules.DESIGN_OPEN]
    if not waiting:
        return ""
    order = ("revision", "received", "working", "sent")
    d = min(waiting, key=lambda x: order.index(x.status))
    label = {
        "received": "디자인 접수",
        "working": "디자인 작업 중",
        "sent": "시안 컨펌 대기",
        "revision": "시안 수정 요청",
    }[d.status]
    return label + (f" 외 {len(waiting) - 1}" if len(waiting) > 1 else "")


def _design_cell(
    c: Cell, requests: list[DesignRequest], designs: list[Design], need: int | None = None
) -> None:
    """고객 발주 전(견적·의뢰) 디자인 칸: 의뢰 상태 → 디자인 작업 상태."""
    live = [d for d in designs if d.status != "stopped"]
    reqs = [r for r in requests if r.status != "stopped"]
    if not reqs and not live:
        c.state, c.text = "todo", "의뢰 전"
        return
    returned = next((r for r in reqs if r.status == "returned"), None)
    if returned is not None:
        c.state = "blocked"
        c.text = "의뢰 보완 요청" + (
            f": {returned.return_reason}" if returned.return_reason else ""
        )
        c.url = f"/sales/requests/{returned.id}"
        return
    draft = next((r for r in reqs if r.status in ("draft", "submitted")), None)
    if draft is not None and not live:
        c.state = "doing"
        c.text = "의뢰 작성 중" if draft.status == "draft" else "의뢰 접수 대기"
        c.url = f"/sales/requests/{draft.id}"
        return
    if not live:  # 의뢰 접수됨, 디자인 작업 시작 전 (12/22: '확정 0/0' 대신)
        c.state, c.text = "doing", "디자인 작업 시작 전"
        c.url = f"/sales/requests/{reqs[0].id}" if reqs else None
        return
    ok = [d for d in live if d.status in sales_rules.DESIGN_USABLE]
    total = max(len(live), need or 0)
    # 고객 컨펌 뒤 디자인 확정(인쇄 사양 확정)까지 해야 끝 (고객 발주 ② 디자인 확정과 같은 기준)
    unfixed = [d for d in ok if d.item.print_confirmed_at is None]
    if len(ok) == total and not unfixed:
        c.state, c.text = "done", f"확정 {len(ok)}/{total}"
        return
    c.state = "doing"
    if len(ok) == total:
        c.text, c.url = f"디자인 확정 전 {len(unfixed)}", f"/sales/designs/{unfixed[0].id}"
        return
    c.text = _design_text(live) or f"확정 {len(ok)}/{total}"
    first = next((d for d in live if d.status not in sales_rules.DESIGN_USABLE), None)
    c.url = f"/sales/designs/{first.id}" if first else None


def _layout_cell(
    db: Session, c: Cell, layouts: list[Layout], job_dies: dict[int, PrepTask] | None = None
) -> None:
    """목형 칸: 판 구성 확정 → 칼사이즈 확정 → 목형 발주 → 입고 (12/22).
    목형은 디자인 의뢰의 판 구성(목형 발주 화면에 올라오는 것)과 생산 확정 Job의 목형 작업만 본다.
    목형이 이미 연결된 판 구성, 목형 작업이 없는 기존 판 구성은 판 구성 확정이면 끝."""
    live = [lay for lay in layouts if lay.status != "stopped"]
    if not live:
        c.state, c.text = "todo", "판 구성 전"
        return
    ok = [lay for lay in live if lay.status == "confirmed"]
    c.state = "done" if len(ok) == len(live) else "doing"
    c.text = f"판 구성 확정 {len(ok)}/{len(live)}"
    first = next((lay for lay in live if lay.status != "confirmed"), live[0])
    c.url = f"/masterdata/layouts/{first.id}"
    if c.state != "done":
        return
    blank = [lay for lay in live if lay.blank_confirmed_at is None]  # 칼사이즈는 판에 하나
    if blank:
        c.state, c.text = "doing", f"칼사이즈 확정 전 {len(blank)}"
        c.url = f"/masterdata/layouts/{blank[0].id}"
        return
    to_order: list[Layout] = []
    ordered: list[PrepTask] = []
    arrived = 0
    for lay in live:
        task = (job_dies or {}).get(lay.id) or die.active_die(db, lay.id)
        if tools.tool(db, lay.id, "MD") is not None or (task and task.status == "done"):
            arrived += 1
        elif task is not None and task.status == "working":
            ordered.append(task)
        elif task is not None or lay.request_id is not None:
            to_order.append(lay)  # 생산 확정 Job의 목형 작업(발주 전) 또는 의뢰 판 구성
    if to_order:
        c.state, c.text, c.url = "doing", f"목형 발주 전 {len(to_order)}", "/design/dies"
    elif ordered:
        due = min((t.due_date for t in ordered if t.due_date), default=None)
        c.state, c.url = "doing", "/design/dies"
        c.text = f"목형 입고 대기 {len(ordered)}" + (f" · {due:%m/%d} 예정" if due else "")
    elif arrived:
        c.text += " · 목형 있음"


@dataclass
class _OrderData:
    """고객 발주 여러 건의 관련 문서를 한 번에 읽어 둔다."""

    jobs: dict[int, list[Job]] = field(default_factory=lambda: defaultdict(list))
    reqs: dict[int, list[Requirement]] = field(default_factory=lambda: defaultdict(list))
    po_lines: dict[int, list[PurchaseOrderLine]] = field(default_factory=lambda: defaultdict(list))
    shipments: dict[int, list[Shipment]] = field(default_factory=lambda: defaultdict(list))
    dies: dict[int, list[PrepTask]] = field(default_factory=lambda: defaultdict(list))  # Job별


def _load(db: Session, order_ids: list[int]) -> _OrderData:
    data = _OrderData()
    if not order_ids:
        return data
    for j in db.scalars(select(Job).where(Job.order_id.in_(order_ids))).unique():
        data.jobs[j.order_id].append(j)
    for r in db.scalars(select(Requirement).where(Requirement.order_id.in_(order_ids))):
        data.reqs[r.order_id].append(r)
    job_order = {j.id: oid for oid, js in data.jobs.items() for j in js}
    line_order = dict(
        db.execute(
            select(SalesOrderLine.id, SalesOrderLine.order_id).where(
                SalesOrderLine.order_id.in_(order_ids)
            )
        ).all()
    )
    conds = [PurchaseOrderLine.preorder_order_id.in_(order_ids)]
    if job_order:
        conds.append(PurchaseOrderLine.job_id.in_(job_order))
    if line_order:
        conds.append(PurchaseOrderLine.order_line_id.in_(line_order))
    for pl in db.scalars(select(PurchaseOrderLine).where(or_(*conds))).unique():
        oid = (
            pl.preorder_order_id
            or (job_order.get(pl.job_id) if pl.job_id else None)
            or (line_order.get(pl.order_line_id) if pl.order_line_id else None)
        )
        if oid is not None:
            data.po_lines[oid].append(pl)
    for s in db.scalars(select(Shipment).where(Shipment.order_id.in_(order_ids))).unique():
        data.shipments[s.order_id].append(s)
    if job_order:
        for t in db.scalars(
            select(PrepTask).where(
                PrepTask.job_id.in_(job_order),
                PrepTask.task_code == die.DIE,
                PrepTask.status != "skipped",
            )
        ):
            data.dies[t.job_id].append(t)  # type: ignore[index]
    return data


def _pending(pl: PurchaseOrderLine) -> list[Any]:
    """아직 안 들어온 납품 일정 (확약·출하 통지)."""
    return [d for d in pl.deliveries if d.status in mat_rules.PENDING_DELIVERY]


def _order_row(db: Session, o: SalesOrder, data: _OrderData) -> Row:
    cells = _cells()
    act = [ln for ln in o.lines if ln.status != "cancelled"]
    steps = {s.no: s for s in sales_svc.order_steps(o)}
    cancelled = o.status == "cancelled"

    # 견적
    q = cells["quote"]
    if o.quote is not None:
        q.state, q.text, q.url = "done", "고객 발주", f"/sales/quotes/{o.quote_id}"
    else:
        q.state, q.text = "na", "견적 없음"

    # 디자인 (고객 발주 단계 ②)
    d = cells["design"]
    st = steps[2]
    if not st.lines:
        d.state, d.text = "na", "인쇄 없음"
    else:
        designs = [ln.design for ln in st.lines if ln.design is not None]
        d.text = f"확정 {len(st.done)}/{len(st.lines)}"
        if len(st.done) == len(st.lines):
            d.state = "done"
        else:
            d.state = "doing"
            missing = [ln.item for ln in st.lines if ln.design is None]
            unfixed = [
                ln
                for ln in st.lines
                if ln.design is not None
                and ln.design.status in sales_rules.DESIGN_USABLE
                and (plate := sales_svc.plate_of(ln)) is not None
                and plate.print_confirmed_at is None
            ]
            d.text = _design_text(designs) or (
                f"디자인 없음: {missing[0].name}"
                + (f" 외 {len(missing) - 1}" if len(missing) > 1 else "")
                if missing
                else f"디자인 확정 전 {len(unfixed)}"
                if unfixed
                else d.text
            )
            first = next((x for x in designs if x.status not in sales_rules.DESIGN_USABLE), None)
            d.url = f"/sales/designs/{first.id}" if first else f"/sales/orders/{o.id}"
        held = [ln for ln in act if ln.on_hold]
        if held:
            d.state = "blocked"
            d.text = "보류: " + (held[0].hold_reason or "고객 발주 후 디자인 변경")

    # 목형 (고객 발주 단계 ③)
    m = cells["die"]
    st = steps[3]
    if not st.lines:
        m.state, m.text = "na", "구매품"
    else:
        layouts = {ln.layout.id: ln.layout for ln in st.lines if ln.layout is not None}
        if len(layouts) == 0:
            m.state, m.text = "doing", "판 구성 없음"
        else:
            job_dies = {
                t.layout_id or j.layout_id: t
                for j in data.jobs[o.id]
                if j.status != "cancelled"
                for t in data.dies.get(j.id, [])
            }
            _layout_cell(db, m, list(layouts.values()), job_dies)
            if len(st.done) < len(st.lines) and m.state == "done":
                m.state = "doing"
            if any(ln.layout is None for ln in st.lines):
                m.state, m.text = (
                    "doing",
                    f"판 구성 없는 제품 {sum(ln.layout is None for ln in st.lines)}",
                )

    # 고객 발주: 1차 확정 → 납기 확정 → 생산 확정
    s = cells["order"]
    s.url = f"/sales/orders/{o.id}"
    if o.status == "draft":
        s.state, s.text = "doing", "1차 확정 전"
    elif not steps[4].complete:
        st = steps[4]
        if any(sales_svc.due_ready(o, ln) for ln in act):
            s.state = "doing"
            s.text = f"납기 확정 {len(st.done)}/{len(st.lines)}"
        else:
            s.state, s.text = "todo", "디자인·목형 기다림"
    elif not steps[5].complete:
        st = steps[5]
        s.state = "doing"
        s.text = f"생산 확정 {len(st.done)}/{len(st.lines)}"
        block = next((ln.release_block for ln in st.lines if ln.release_block), None)
        if block:
            s.state, s.text = "blocked", f"생산 확정 대기: {block}"
    else:
        s.state, s.text = "done", "생산 확정"

    # 자재: 이 고객 발주의 발주 줄 (Job 소요·라인·선발주)
    mat = cells["material"]
    pls = [pl for pl in data.po_lines[o.id] if pl.status != "cancelled"]
    not_ordered = [r for r in data.reqs[o.id] if r.action == "purchase" and r.po_line_id is None]
    if not pls and not not_ordered:
        if data.jobs[o.id] or (o.status == "confirmed" and steps[5].complete):
            mat.state, mat.text = "done", "재고 충당"
        else:
            mat.state, mat.text = "todo", ""
    else:
        # 덜 들어왔는데 더 올 일정이 없는 줄(수량 부족·불합격)도 들어온 것으로 센다 (12/22)
        short = [
            pl
            for pl in pls
            if pl.status in ("partial", "done")
            and not _pending(pl)
            and mat_svc.received_total(pl) < pl.qty
        ]
        got = [pl for pl in pls if pl.status == "done" or pl in short]
        mat.url = f"/purchase/orders/{pls[0].po_id}" if pls else "/purchase/orders"
        if not_ordered:
            mat.state, mat.text = "doing", f"발주 전 {len(not_ordered)}"
        elif len(got) == len(pls):
            mat.state, mat.text = "done", f"입고 {len(got)}/{len(pls)}"
            if short:
                mat.text += f" · 덜 들어옴 {len(short)}"
        else:
            mat.state = "doing"
            wait = [pl for pl in pls if pl not in got]
            # 예정일 = 남은 납품 일정의 확약일 (없으면 조정·필요일)
            dates = [
                min((d.confirmed_date for d in _pending(pl)), default=None)
                or pl.adjust_date
                or pl.required_date
                for pl in wait
            ]
            nxt = min((x for x in dates if x), default=None)
            mat.text = f"입고 {len(got)}/{len(pls)}" + (f" · {nxt:%m/%d} 예정" if nxt else "")
            bad = next((pl for pl in wait if pl.status in ("rejected", "adjust")), None)
            if bad is not None:
                mat.state = "blocked"
                mat.text = "공급사 " + ("거절" if bad.status == "rejected" else "조정 요청")
                mat.url = f"/purchase/orders/{bad.po_id}"

    # 생산: Job 작업지시
    p = cells["production"]
    made = [ln for ln in act if not sales_svc.bought_product(ln)]
    jobs = [j for j in data.jobs[o.id] if j.status != "cancelled"]
    if not made:
        p.state, p.text = "na", "구매품"
    elif not jobs:
        p.state, p.text = "todo", ""
    else:
        wos = [w for j in jobs for w in j.work_orders if w.status != "cancelled"]
        fin = [w for w in wos if w.status == "done"]
        p.url = f"/production/jobs/{jobs[0].id}"
        if (wos and len(fin) == len(wos)) or all(j.status == "closed" for j in jobs):
            p.state, p.text = "done", "생산 완료"
        else:
            p.state = "doing"
            cur = next((w for w in wos if w.status in ("working", "remake")), None) or next(
                (w for w in sorted(wos, key=lambda w: w.routing_seq) if w.status == "waiting"),
                None,
            )
            p.text = f"공정 {len(fin)}/{len(wos)}" + (f" · {cur.process.name}" if cur else "")
            if cur is not None:
                p.url = f"/production/jobs/{cur.job_id}"
            hold = next((j for j in jobs if j.status == "hold"), None)
            if hold is not None:
                p.state = "blocked"
                p.text = "Job 보류" + (f": {hold.hold_reason}" if hold.hold_reason else "")
                p.url = f"/production/jobs/{hold.id}"

    # 출하: 확정 출하 수량 / 고객 발주 수량 (고객 발주 라인만, 구성품 빼고)
    sh = cells["ship"]
    roots = [ln for ln in act if ln.parent_line_id is None]
    need = sum((ln.qty for ln in roots), Decimal(0))
    root_ids = {ln.id for ln in roots}
    ships = [x for x in data.shipments[o.id] if x.status != "cancelled"]
    shipped = sum(
        (
            sl.qty
            for x in ships
            if x.status == "confirmed"
            for sl in x.lines
            if sl.order_line_id in root_ids
        ),
        Decimal(0),
    )
    done_ships = [x for x in ships if x.status == "confirmed"]
    if ships:
        sh.url = f"/shipping/shipments/{ships[-1].id}"
    finished_on = None
    if need and shipped >= need:
        sh.state, sh.text = "done", "출하 완료"
        finished_on = max(x.ship_date for x in done_ships)
    elif shipped > 0:
        sh.state, sh.text = "doing", f"부분 출하 {shipped:,.0f}/{need:,.0f}"
    elif any(x.status == "draft" for x in ships):
        sh.state, sh.text = "doing", "출하 지시"
    elif all(ln.status == "shipped" for ln in roots) and roots:
        sh.state, sh.text = "done", "출하 완료"
    elif not cancelled and (
        p.state == "done" or (p.state == "na" and mat.state == "done" and o.status == "confirmed")
    ):
        sh.state, sh.text = "doing", "출하 대기"  # 생산(구매품은 입고)이 끝나면 출하 차례
    else:
        sh.state = "todo"

    due = o.due_date or min((ln.due_date for ln in roots if ln.due_date), default=None)
    return Row(
        kind="order",
        obj=o,
        customer=o.customer,
        code=o.code,
        products=[ln.item for ln in roots],
        qtys=[ln.qty for ln in roots],
        due=due,
        owner=_user(db, o.created_by),
        cells=list(cells.values()),
        closed=cancelled,
        finished_on=finished_on,
    )


def _quote_row(db: Session, q: Quote) -> Row:
    cells = _cells()
    c = cells["quote"]
    c.url = f"/sales/quotes/{q.id}"
    c.state = "doing" if q.status in ("draft", "sent") else "done"
    c.text = sales_rules.QUOTE_STATUS[q.status]
    if q.status == "lost":
        c.state, c.text = "na", "실주"
        if why := sales_rules.lost_text(q.lost_kind, q.lost_reason):
            c.text += f" ({why})"
    requests = list(db.scalars(select(DesignRequest).where(DesignRequest.quote_id == q.id)))
    design_reqs = [r for r in requests if r.kind == "design"]
    designs = sales_svc.designs_of_quote(db, q)
    _design_cell(cells["design"], design_reqs, designs)
    if design_reqs and cells["design"].url is None:
        cells["design"].url = f"/sales/requests/{design_reqs[0].id}"
    # 판: 목형 의뢰의 판 + 견적 줄에 지정한 판 (확정된 기존 판을 쓰는 견적)
    layouts = {lay.id: lay for lay in layouts_of(db, [r.id for r in requests])}
    for ln in q.lines:
        if ln.layout_id and ln.layout_id not in layouts and (lay := db.get(Layout, ln.layout_id)):
            layouts[lay.id] = lay
    if layouts:
        _layout_cell(db, cells["die"], list(layouts.values()))
    cells["order"].text = "고객 발주 전"
    due = min((r.due_date for r in requests if r.due_date), default=None)
    return Row(
        kind="quote",
        obj=q,
        customer=q.customer,
        code=q.code,
        products=[ln.item for ln in q.lines],
        due=due,
        owner=_user(db, q.created_by),
        cells=list(cells.values()),
        closed=q.status == "lost",
    )


def _request_row(db: Session, r: DesignRequest) -> Row:
    cells = _cells()
    cells["quote"].state, cells["quote"].text = "na", "견적 없음"
    if r.kind == "design":
        designs = list(
            db.scalars(
                select(Design).where(Design.request_item_id.in_([it.id for it in r.items] or [0]))
            )
        )
        _design_cell(cells["design"], [r], designs, need=len(r.items))
        if cells["design"].url is None:
            cells["design"].url = f"/sales/requests/{r.id}"
        products = [it.item for it in r.items if it.item is not None]
    else:
        cells["design"].state, cells["design"].text = "na", "목형 의뢰"
        products = list(
            {
                ll.item_id: ll.item
                for it in r.items
                if it.layout is not None
                for ll in it.layout.lines
            }.values()
        )
    layouts = layouts_of(db, [r.id])
    if layouts:
        _layout_cell(db, cells["die"], layouts)
    cells["order"].text = "고객 발주 전"
    return Row(
        kind="request",
        obj=r,
        customer=r.customer,
        code=r.code,
        products=products,
        due=r.due_date,
        owner=_user(db, r.created_by),
        cells=list(cells.values()),
        closed=r.status == "stopped",
    )


def layouts_of(db: Session, request_ids: list[int]) -> list[Layout]:
    """칼선 의뢰의 판: 의뢰 칼선의 판배열을 쓰는 판 (12/29), 예전 의뢰는 의뢰 줄의 판."""
    if not request_ids:
        return []
    set_ids = select(DesignRequestItem.dieline_set_id).where(
        DesignRequestItem.request_id.in_(request_ids),
        DesignRequestItem.dieline_set_id.is_not(None),
    )
    lay_ids = select(DesignRequestItem.layout_id).where(
        DesignRequestItem.request_id.in_(request_ids), DesignRequestItem.layout_id.is_not(None)
    )
    return list(
        db.scalars(
            select(Layout)
            .outerjoin(Dieline, Dieline.id == Layout.dieline_id)
            .where(Layout.id.in_(lay_ids) | Dieline.set_id.in_(set_ids))
            .order_by(Layout.id)
        ).unique()
    )


def _user(db: Session, uid: int | None) -> AppUser | None:
    return db.get(AppUser, uid) if uid else None


# ---------------------------------------------------------- 할 일 (7.21: 누가·무엇을·어디서)

# (단계, 칸 글 시작) → (차례 부서, 할 일). 위에서부터 먼저 맞는 것.
# 칸 글이 바뀌면 여기도 맞춘다.
HINTS: list[tuple[str, str, str, str]] = [
    ("quote", "작성", "sales", "견적을 계산해 고객에게 제출 (영업 → 견적)"),
    (
        "quote",
        "제출",
        "sales",
        "고객 회신을 받아 고객 발주로 만들기, 안 되면 실주 처리 (영업 → 견적)",
    ),
    ("design", "의뢰 작성 중", "sales", "디자인 의뢰를 채워 제출 (영업 → 디자인 의뢰)"),
    ("design", "의뢰 접수 대기", "design", "디자인 의뢰 접수 (디자인 → 디자인 의뢰)"),
    ("design", "의뢰 보완 요청", "sales", "보완 요청을 고쳐 의뢰를 다시 제출 (디자인 의뢰)"),
    ("design", "디자인 접수", "design", "시안을 만들어 발송 (디자인 → 디자인 작업)"),
    ("design", "디자인 작업 중", "design", "시안을 만들어 발송 (디자인 → 디자인 작업)"),
    ("design", "시안 수정 요청", "design", "수정 시안을 다시 발송 (디자인 → 디자인 작업)"),
    ("design", "시안 컨펌 대기", "sales", "고객 컨펌을 받아 디자인 작업에 '컨펌' 기록"),
    (
        "design",
        "디자인 없음",
        "sales",
        "고객 발주 라인에 디자인을 잇거나 디자인 의뢰 (영업 → 고객 발주)",
    ),
    ("design", "보류", "sales", "디자인 변경을 마치고 고객 발주 라인 보류 해제 (영업 → 고객 발주)"),
    (
        "design",
        "디자인 작업 시작 전",
        "design",
        "담당자를 정해 디자인 작업 시작 (디자인 → 디자인 의뢰)",
    ),
    ("design", "디자인 확정 전", "design", "디자인 확정으로 인쇄 사양 확정 (디자인 → 디자인 작업)"),
    ("design", "", "design", "디자인 확정 (디자인 → 디자인 작업)"),
    ("die", "칼사이즈 확정 전", "die", "칼사이즈 확정 (디자인 → 칼사이즈 확정)"),
    ("die", "목형 발주 전", "die", "목형 업체·목형비를 넣어 발주 (디자인 → 목형 발주)"),
    ("die", "목형 입고 대기", "die", "목형이 들어오면 입고 처리 (디자인 → 목형 발주)"),
    ("die", "", "die", "판 구성을 작성·확정 (디자인 → 판 구성)"),
    ("order", "1차 확정 전", "sales", "고객 발주 내용을 확인하고 '1차 확정' (영업 → 고객 발주)"),
    (
        "order",
        "납기 확정",
        "sales",
        "고객 발주 ④ 납기 확정에서 라인별 '납기 확정' (영업 → 고객 발주)",
    ),
    (
        "order",
        "생산 확정 대기",
        "sales",
        "대기 이유를 풀면 다음 생산 확정 때 진행 (영업 → 생산 확정)",
    ),
    (
        "order",
        "생산 확정",
        "sales",
        "생산 확정 시각에 자동 진행, 급하면 '생산 확정' (영업 → 생산 확정)",
    ),
    ("material", "발주 전", "purchase", "발주서를 만들어 공급사에 발주 (자재구매 → 발주)"),
    ("material", "공급사", "purchase", "공급사 회신 확인 후 조정 승인·다시 발주 (자재구매 → 발주)"),
    ("material", "입고", "purchase", "들어오면 입고 처리 (자재구매 → 입고)"),
    ("production", "Job 보류", "production", "보류 이유를 풀고 Job 보류 해제 (생산관리 → Job)"),
    ("production", "", "production", "작업계획에 편성하고 현장 실적 입력 (생산관리 → 작업계획)"),
    ("ship", "출하 대기", "shipping", "출하 지시를 만들고 적재·출하 확정 (출하)"),
    ("ship", "출하 지시", "shipping", "적재하고 출하 확정 (출하)"),
    ("ship", "부분 출하", "shipping", "남은 수량 출하 (출하)"),
]


def _hint(c: Cell) -> None:
    if not c.active:
        return
    for stage, prefix, owner, todo in HINTS:
        if stage == c.stage and c.text.startswith(prefix):
            c.owner, c.todo = owner, todo
            return


def _finish(db: Session, rows: list[Row]) -> None:
    """할 일·차례 부서를 붙이고 단계 기한을 계산한다."""
    for row in rows:
        for c in row.cells:
            _hint(c)
    _apply_deadlines(db, rows)


# ------------------------------------------------------------------ 지연


def _apply_deadlines(db: Session, rows: list[Row]) -> None:
    days = setting.get(db, STAGE_DAYS)
    warn = setting.get(db, WARN_DAYS)
    today = clock.today()
    for row in rows:
        if row.due is None or row.closed:
            continue
        for c in row.cells:
            n = days.get(c.stage)
            if n is None or c.state in ("na", "done"):
                continue
            c.deadline = date.fromordinal(row.due.toordinal() - n)
            left = (c.deadline - today).days
            c.late = "late" if left < 0 else ("warn" if left <= warn else "")


# ------------------------------------------------------------------ 목록

Show = Literal["open", "close", "all"]
SHOW_LABEL = {"open": "진행 중", "close": "마감 전까지", "all": "전체"}


@dataclass
class Filter:
    q: str = ""
    customer_id: int | None = None
    owner_id: int | None = None
    dept: str = ""  # DEPTS 키: 그 부서 차례만
    blocked: bool = False  # 막힘·지연만
    show: Show = "close"


def board(db: Session, f: Filter, limit: int = 300) -> list[Row]:
    """진행 현황 줄. 기본(마감 전까지): 진행 중 + 출하 끝났지만 그달 마감 잠금 전인 고객 발주."""
    order_stmt = select(SalesOrder)
    quote_stmt = select(Quote).where(
        ~select(SalesOrder.id).where(SalesOrder.quote_id == Quote.id).exists()
    )
    req_stmt = select(DesignRequest).where(DesignRequest.quote_id.is_(None))
    if f.show != "all":
        order_stmt = order_stmt.where(SalesOrder.status != "cancelled")
        quote_stmt = quote_stmt.where(Quote.status.in_(("draft", "sent")))
        req_stmt = req_stmt.where(DesignRequest.status.in_(sales_rules.REQUEST_ACTIVE))
    if f.customer_id:
        order_stmt = order_stmt.where(SalesOrder.customer_id == f.customer_id)
        quote_stmt = quote_stmt.where(Quote.customer_id == f.customer_id)
        req_stmt = req_stmt.where(DesignRequest.customer_id == f.customer_id)
    if f.owner_id:
        order_stmt = order_stmt.where(SalesOrder.created_by == f.owner_id)
        quote_stmt = quote_stmt.where(Quote.created_by == f.owner_id)
        req_stmt = req_stmt.where(DesignRequest.created_by == f.owner_id)
    orders = list(db.scalars(order_stmt.order_by(SalesOrder.id.desc()).limit(limit)).unique())
    data = _load(db, [o.id for o in orders])
    rows = [_order_row(db, o, data) for o in orders]
    rows += [
        _quote_row(db, q) for q in db.scalars(quote_stmt.order_by(Quote.id.desc()).limit(limit))
    ]
    rows += [
        _request_row(db, r)
        for r in db.scalars(req_stmt.order_by(DesignRequest.id.desc()).limit(limit)).unique()
    ]
    _mark_locked(db, rows)
    if f.show == "open":
        rows = [r for r in rows if not r.done and not r.closed]
    elif f.show == "close":
        rows = [r for r in rows if not r.closed and not (r.done and r.locked)]
    if f.q:
        needle = f.q.strip().lower()
        rows = [r for r in rows if needle in _haystack(r)]
    _finish(db, rows)
    if f.dept in DEPTS:
        rows = [r for r in rows if f.dept in r.now_depts]
    if f.blocked:
        rows = [r for r in rows if r.blocked or r.late == "late"]
    rows.sort(key=_sort_key)
    return rows


def _haystack(r: Row) -> str:
    parts = [r.code, r.customer.name, r.customer.code or ""]
    parts += [f"{it.name} {it.code}" for it in r.products]
    return " ".join(parts).lower()


def _sort_key(r: Row) -> tuple:
    # 막힘·지연 먼저, 다음 납기 빠른 순, 완료는 뒤로
    return (
        r.done,
        not (r.blocked or r.late == "late"),
        r.due or date.max,
        -r.obj.id,
    )


def _mark_locked(db: Session, rows: list[Row]) -> None:
    months = {month_of(r.finished_on) for r in rows if r.finished_on}
    if not months:
        return
    locked = set(
        db.scalars(
            select(MonthClose.month).where(
                MonthClose.month.in_(months), MonthClose.lock_at.is_not(None)
            )
        )
    )
    for r in rows:
        if r.finished_on and month_of(r.finished_on) in locked:
            r.locked = True


@dataclass
class Group:
    customer: Any
    rows: list[Row]

    @property
    def blocked(self) -> int:
        return sum(1 for r in self.rows if r.blocked or r.late == "late")

    @property
    def open(self) -> int:
        return sum(1 for r in self.rows if not r.done)


def by_customer(rows: list[Row]) -> list[Group]:
    """고객으로 묶는다. 고객 순서는 그 고객의 첫 줄 순서 (막힘·납기 빠른 고객이 위)."""
    groups: dict[int, Group] = {}
    for r in rows:
        groups.setdefault(r.customer.id, Group(r.customer, [])).rows.append(r)
    return list(groups.values())


@dataclass
class Summary:
    open: int
    blocked: int
    late: int
    ship_week: int


def summary(rows: list[Row]) -> Summary:
    today = clock.today()
    return Summary(
        open=sum(1 for r in rows if not r.done),
        blocked=sum(1 for r in rows if r.blocked),
        late=sum(1 for r in rows if r.late == "late"),
        ship_week=sum(
            1
            for r in rows
            if r.kind == "order" and not r.done and r.due and 0 <= (r.due - today).days <= 7
        ),
    )


# ------------------------------------------------------------------ 한 줄 (상세 패널)


def get_row(db: Session, kind: str, obj_id: int) -> Row | None:
    if kind == "order":
        o = db.get(SalesOrder, obj_id)
        row = _order_row(db, o, _load(db, [o.id])) if o else None
    elif kind == "quote":
        q = db.get(Quote, obj_id)
        if q is None:
            return None
        won = db.scalar(select(SalesOrder).where(SalesOrder.quote_id == q.id).limit(1))
        row = _order_row(db, won, _load(db, [won.id])) if won else _quote_row(db, q)
    elif kind == "request":
        r = db.get(DesignRequest, obj_id)
        row = _request_row(db, r) if r else None
    else:
        return None
    if row is not None:
        _finish(db, [row])
    return row


@dataclass(frozen=True)
class Doc:
    entity: str  # activity_log.entity
    id: int
    code: str
    label: str  # 문서 종류
    url: str


def related_docs(db: Session, row: Row) -> list[Doc]:
    """이 줄에 이어진 문서 (진행 기록을 합칠 대상). 흐름 순서."""
    docs: list[Doc] = []

    def add(entity: str, obj: Any, label: str, url: str) -> None:
        if obj is not None and all(not (d.entity == entity and d.id == obj.id) for d in docs):
            docs.append(Doc(entity, obj.id, obj.code, label, url.format(obj.id)))

    quote: Quote | None = None
    order: SalesOrder | None = None
    requests: list[DesignRequest] = []
    if row.kind == "order":
        order = row.obj
        quote = row.obj.quote
    elif row.kind == "quote":
        quote = row.obj
    else:
        requests = [row.obj]
    if quote is not None:
        add("quote", quote, "견적", "/sales/quotes/{}")
        requests = list(db.scalars(select(DesignRequest).where(DesignRequest.quote_id == quote.id)))
    for r in requests:
        add("design_request", r, sales_rules.REQUEST_KIND[r.kind], "/sales/requests/{}")
    designs: list[Design] = []
    if quote is not None:
        designs += sales_svc.designs_of_quote(db, quote)
    for r in requests:
        ids = [it.id for it in r.items]
        if ids:
            designs += list(db.scalars(select(Design).where(Design.request_item_id.in_(ids))))
    if order is not None:
        designs += [ln.design for ln in order.lines if ln.design is not None]
    for d in designs:
        add("design", d, "디자인", "/sales/designs/{}")
    if order is not None:
        add("sales_order", order, "고객 발주", "/sales/orders/{}")
        data = _load(db, [order.id])
        for j in data.jobs[order.id]:
            add("job", j, "Job", "/production/jobs/{}")
        for pid in dict.fromkeys(pl.po_id for pl in data.po_lines[order.id]):
            add("purchase_order", db.get(PurchaseOrder, pid), "발주", "/purchase/orders/{}")
        job_ids = [j.id for j in data.jobs[order.id]]
        if job_ids:
            for os_ in db.scalars(
                select(OutsourceOrder)
                .join(WorkOrder, WorkOrder.id == OutsourceOrder.work_order_id)
                .where(WorkOrder.job_id.in_(job_ids))
            ):
                add("outsource_order", os_, "외주", "/outsource/orders/{}")
        for s in data.shipments[order.id]:
            add("shipment", s, "출하", "/shipping/shipments/{}")
    return docs


def main_doc(row: Row) -> Any:
    """진행 현황에서 쓴 기록이 남는 문서: 고객 발주 건 → 고객
    발주, 견적 건 → 견적, 의뢰 건 → 의뢰."""
    return row.obj


@dataclass(frozen=True)
class LogLine:
    """한 줄: 상태·컨펌 기록(log) 또는 게시판 글(post) 중 하나 (12/28 게시판 통합)."""

    doc: Doc
    log: ActivityLog | None = None
    post: BoardPost | None = None

    @property
    def at(self) -> Any:
        return self.log.created_at if self.log is not None else self.post.created_at  # type: ignore[union-attr]


def merged_logs(db: Session, docs: list[Doc], limit: int = 300) -> list[LogLine]:
    """이어진 문서들의 기록과 게시판 글을 최근 것부터 한 줄로."""
    if not docs:
        return []
    by_key = {(d.entity, d.id): d for d in docs}
    logs = db.scalars(
        select(ActivityLog)
        .where(tuple_(ActivityLog.entity, ActivityLog.entity_id).in_(list(by_key)))
        .order_by(ActivityLog.created_at.desc(), ActivityLog.id.desc())
        .limit(limit)
    ).unique()
    posts = db.scalars(
        select(BoardPost)
        .where(tuple_(BoardPost.entity, BoardPost.entity_id).in_(list(by_key)))
        .order_by(BoardPost.created_at.desc(), BoardPost.id.desc())
        .limit(limit)
    ).unique()
    out = [LogLine(by_key[(lg.entity, lg.entity_id)], log=lg) for lg in logs]
    out += [LogLine(by_key[(p.entity, p.entity_id)], post=p) for p in posts]
    out.sort(key=lambda ln: ln.at, reverse=True)
    return out[:limit]


# ------------------------------------------------------------------ 알림 받을 곳


def recipients(db: Session, targets: list[str]) -> list[int]:
    """'dept:design' → 그 부서 담당자 (시스템 관리자 빼고), 'user:12' → 그 사람."""
    from app.core.auth.service import users_with_permission

    out: list[int] = []
    for t in targets:
        kind, _, val = t.partition(":")
        if kind == "dept" and val in DEPTS:
            for p in DEPTS[val].perms:
                out += users_with_permission(db, p, explicit=True)
        elif kind == "user" and val.isdigit():
            u = db.get(AppUser, int(val))
            if u is not None and u.is_active and u.kind == "internal":
                out.append(u.id)
    return list(dict.fromkeys(out))


def internal_users(db: Session) -> list[AppUser]:
    return list(
        db.scalars(
            select(AppUser)
            .where(AppUser.kind == "internal", AppUser.is_active.is_(True))
            .order_by(AppUser.name)
        ).unique()
    )


def sales_reps(db: Session) -> list[AppUser]:
    """영업 담당 목록: 영업 권한(견적·고객 발주 작성·확정)이
    있는 사내 사용자 (시스템 관리자 빼고)."""
    ids = set(recipients(db, ["dept:sales"]))
    return [u for u in internal_users(db) if u.id in ids]


def my_depts(can: Any) -> list[str]:
    """이 사용자가 맡는 부서 (권한 기준)."""
    return [k for k, d in DEPTS.items() if any(can(p) for p in d.perms)]


# ------------------------------------------------------------------ 차례 알림 (12/18 남은 일 1)

HANDOFF_NOTIFY: setting.SettingDef[bool] = setting.define(
    "progress.handoff_notify",
    bool,
    True,
    "진행 현황: 단계가 넘어가 새 부서 차례가 되거나 막힘·기한 지남이 생기면 그 부서에 알림",
    "12/18 진행",
)


def turns_of(row: Row) -> list[str]:
    """이 줄의 지금 차례들: '단계:부서:상태' (+ ':late' 기한 지남)."""
    return [
        f"{c.stage}:{c.dept_key}:{c.state}" + (":late" if c.late == "late" else "") for c in row.now
    ]


def _handoff_users(db: Session, row: Row, dept: str) -> list[int]:
    """영업 차례는 그 건의 영업 담당(작성자), 없으면 영업 부서. 다른 부서는 부서 담당자."""
    if dept == "sales" and row.owner is not None and row.owner.is_active:
        return [row.owner.id]
    return recipients(db, [f"dept:{dept}"])


def notify_handoffs(db: Session) -> int:
    """진행 중인 줄의 차례를 지난번과 비교해 새로 생긴 차례를 알린다. 보낸 알림 수.

    - 처음 보는 줄은 기억만 한다 (방금 만든 사람이 할 일이라 알리지 않는다).
    - 같은 단계·부서에서 글만 바뀐 것(입고 0/2 → 1/2)은 알리지 않는다.
    - 진행 현황에서 빠진 줄(완료·취소)은 기억을 지운다.
    """
    from app.core import notify
    from app.domain.progress.models import ProgressTurn

    if not setting.get(db, HANDOFF_NOTIFY):
        return 0
    rows = board(db, Filter(show="open"))
    known = {t.key: t for t in db.scalars(select(ProgressTurn))}
    sent = 0
    for row in rows:
        now = turns_of(row)
        mem = known.pop(row.key, None)
        if mem is None:
            db.add(ProgressTurn(key=row.key, turns=now))
            continue
        new = [t for t in now if t not in mem.turns]
        if new:
            for cell in row.now:
                tid = f"{cell.stage}:{cell.dept_key}:{cell.state}" + (
                    ":late" if cell.late == "late" else ""
                )
                if tid not in new:
                    continue
                what = (
                    "막힘"
                    if cell.state == "blocked"
                    else ("기한 지남" if cell.late == "late" else "차례")
                )
                users = _handoff_users(db, row, cell.dept_key)
                if not users:
                    continue
                notify.notify(
                    db,
                    "progress_turn",
                    f"[진행 현황] {row.customer.name} {row.code}: {cell.label} {what}",
                    body=" · ".join(x for x in (cell.text, cell.todo) if x),
                    link=f"/progress?panel={row.url}",
                    entity=row.obj.__tablename__,
                    entity_id=row.obj.id,
                    user_ids=users,
                )
                sent += len(users)
        if now != mem.turns:
            mem.turns = now
    for gone in known.values():
        db.delete(gone)
    db.flush()
    return sent
