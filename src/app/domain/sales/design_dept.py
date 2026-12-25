"""디자인부 업무 화면 (12/14): 디자인실·목형실·출력실이 품목 정보의 상태를 관리한다.

- 디자인실: 디자인 의뢰·버전·검토와 함께 **인쇄 사양 확정**, 디자인 대장
- 목형실: 판 구성과 함께 **칼사이즈 확정**, **목형 발주·입고**, 목형 대장
- 출력실: 디자인 버전마다 교정지 번호·별색 데이터, 판 구성 × 디자인 버전마다 CIP

기준정보 품목 화면에서는 상태만 보여 주고 이 화면으로 연결한다. 목형은 판 구성에 붙어 있으므로
품목의 목형은 "품목이 들어간 판 구성 → 그 목형 작업·목형"으로 보여 준다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core import clock
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import tools
from app.domain.masterdata.models import Asset, Customer, Item, Layout, LayoutLine
from app.domain.production import die
from app.domain.production.models import Job, PrepTask
from app.domain.sales import rules
from app.domain.sales.models import CipData, Design, DesignRequest, DesignRequestItem
from app.domain.sales.service import design_layouts, latest_design_id, needs_design


def _products(db: Session) -> list[Item]:
    """디자인부가 다루는 품목: 사용 중인 완제품·구성품 (구매해서 파는 완제품 제외)."""
    return [
        it
        for it in db.scalars(
            select(Item)
            .where(Item.category.in_(md_rules.SPEC_CATEGORIES), Item.is_active.is_(True))
            .order_by(Item.code)
        )
        if not md_rules.is_bought(it.category, {"procurement": it.procurement})
    ]


# ================================================================ 디자인실: 인쇄 사양


def _by_plate(items: list[Item]) -> list[tuple[Layout | None, list[Item]]]:
    """판 먼저 구조 (12/24): 인쇄 사양·칼사이즈 확정은 판에 하나 → 같은 판 제품을 한 줄로."""
    groups: dict[int, list[Item]] = {}
    plates: dict[int, Layout] = {}
    out: list[tuple[Layout | None, list[Item]]] = []
    for it in items:
        lay = it.plate
        if lay is None:
            out.append((None, [it]))
            continue
        plates[lay.id] = lay
        groups.setdefault(lay.id, []).append(it)
    out += [(plates[k], v) for k, v in groups.items()]
    return out


@dataclass
class PrintRow:
    item: Item  # 확정 화면을 여는 제품 (그 판의 첫 제품)
    design: Design | None  # 최근 디자인 버전
    layout: Layout | None = None  # 판 (인쇄 사양은 판에 하나)
    items: list[Item] = field(default_factory=list)  # 같은 판 제품

    @property
    def confirmed(self) -> bool:
        return self.item.print_confirmed_at is not None


def print_queue(db: Session, *, show_all: bool = False) -> list[PrintRow]:
    """인쇄 사양 확정 대상 (인쇄하는 판). 기본은 확정 전만. 같은 판 제품은 한 줄."""
    rows = []
    printed = [it for it in _products(db) if needs_design(it)]
    for lay, items in _by_plate(printed):
        it = items[0]
        if it.print_confirmed_at and not show_all:
            continue
        did = latest_design_id(db, it.id)
        rows.append(PrintRow(it, db.get(Design, did) if did else None, lay, items))
    return sorted(rows, key=lambda r: (r.confirmed, r.item.code))


# ================================================================ 목형실: 판 구성·목형·칼사이즈


@dataclass
class LayoutDie:
    """품목이 들어간 판 구성 하나와 그 목형 (작업·자산)."""

    layout: Layout
    up: int
    task: PrepTask | None
    assets: list[Asset] = field(default_factory=list)

    @property
    def die_status(self) -> str:
        if self.assets:
            return "목형 있음"
        if self.task is not None:
            return "입고 완료" if self.task.status == "done" else "발주함"
        if self.layout.status != "confirmed":
            return "판 구성 확정 전"
        return "발주 전"


def _layout_die(db: Session, lay: Layout, up: int) -> LayoutDie:
    have = tools.tool(db, lay.id, "MD")  # 판배열 목형 칸 (12/17, 여러 판 구성이 함께 쓴다)
    return LayoutDie(lay, up, die.active_die(db, lay.id), [have] if have else [])


def item_layout_dies(db: Session, item: Item) -> list[LayoutDie]:
    """품목의 목형 = 품목이 들어간 판 구성마다 목형 작업·목형 (기준 판 구성 먼저)."""
    rows = db.execute(
        select(Layout, LayoutLine.up)
        .join(LayoutLine, LayoutLine.layout_id == Layout.id)
        .where(LayoutLine.item_id == item.id, Layout.status != "stopped")
    ).all()
    out = [_layout_die(db, lay, up) for lay, up in rows]
    return sorted(out, key=lambda r: (r.layout.id != item.base_layout_id, r.layout.code))


@dataclass
class BlankRow:
    item: Item  # 확정 화면을 여는 제품 (그 판의 첫 제품)
    layouts: list[LayoutDie]
    layout: Layout | None = None  # 판 (칼사이즈는 목형과 1:1, 판에 하나)
    items: list[Item] = field(default_factory=list)

    @property
    def confirmed(self) -> bool:
        return self.item.blank_confirmed_at is not None


def blank_queue(db: Session, *, show_all: bool = False) -> list[BlankRow]:
    """칼사이즈 확정 대상 (판마다 한 줄). 기본은 확정 전만."""
    rows = []
    for lay, items in _by_plate(_products(db)):
        it = items[0]
        if lay is None or (it.blank_confirmed_at is not None and not show_all):
            continue  # 판이 없는 제품(구매 구성품)은 칼사이즈가 없다
        rows.append(BlankRow(it, item_layout_dies(db, it), lay, items))
    return sorted(rows, key=lambda r: (r.confirmed, r.item.code))


# ================================================================ 목형실: 목형 작업 (12/25)
# 판마다 한 줄. 의뢰 → 접수 → 작업(판 구성·칼사이즈) → 기존 목형 연결 또는 신규·수정 발주 = 확정
# → 입고(생산관리)·연결 → 목형 대장. 의뢰 없이 생산 확정된 Job의 목형도 같은 목록에.

DIE_TABS = {
    "new": "새 의뢰",
    "working": "작업 중",
    "waiting": "입고 대기",
    "done": "끝",
    "all": "전체",
}
DIE_DONE_DAYS = 30
DIE_STAGE = {"new": "새 의뢰", "working": "작업 중", "waiting": "입고 대기", "done": "끝"}


@dataclass
class DieRow:
    layout: Layout
    request: DesignRequest | None  # 목형 의뢰 (없으면 생산 확정 Job)
    ri: DesignRequestItem | None
    task: PrepTask | None  # 목형 작업 (발주)
    asset: Asset | None  # 판에 연결된 목형
    job_code: str | None = None  # 출처가 생산 확정 Job일 때
    job_id: int | None = None

    @property
    def confirmed(self) -> bool:
        return self.layout.status == "confirmed" and self.layout.blank_confirmed_at is not None

    @property
    def stage(self) -> str:
        if self.request is not None and self.request.status == "submitted":
            return "new"
        if self.task is not None and self.task.status == "done":
            return "done"
        if self.task is not None and self.task.ordered_at is not None:
            return "waiting"
        if self.asset is not None and self.task is None and self.confirmed:
            return "done"  # 기존 목형 연결로 확정
        return "working"

    @property
    def stage_label(self) -> str:
        return DIE_STAGE[self.stage]

    @property
    def blank_missing(self) -> bool:
        return self.stage == "working" and not (
            self.layout.blank_length and self.layout.blank_width
        )

    @property
    def finished_at(self) -> datetime | None:
        if self.task is not None and self.task.done_at is not None:
            return self.task.done_at
        if self.request is not None:
            return self.request.confirmed_at
        return None

    @property
    def url(self) -> str:
        if self.ri is not None:
            return f"/design/dies/plates/{self.ri.id}"
        return f"/masterdata/layouts/{self.layout.id}"


def die_rows(db: Session, q: str | None = None) -> list[DieRow]:
    """목형 작업 목록의 모든 줄 (탭 나누기 전). 같은 판이 의뢰 여러 건에 있으면 의뢰마다 한 줄."""
    like = f"%{q.strip()}%" if q and q.strip() else None
    out: list[DieRow] = []
    stmt = (
        select(DesignRequest, DesignRequestItem, Layout)
        .join(DesignRequestItem, DesignRequestItem.request_id == DesignRequest.id)
        .join(Layout, Layout.id == DesignRequestItem.layout_id)
        .outerjoin(Customer, Customer.id == Layout.customer_id)
        .where(
            DesignRequest.kind == "die",
            DesignRequest.status.in_(("submitted", "accepted", "working", "confirmed")),
            Layout.status != "stopped",
        )
    )
    if like:
        stmt = stmt.where(
            or_(
                DesignRequest.code.ilike(like),
                Layout.code.ilike(like),
                Layout.name.ilike(like),
                Customer.name.ilike(like),
            )
        )
    seen_tasks: set[int] = set()
    for req, ri, lay in db.execute(
        stmt.order_by(DesignRequest.due_date.nulls_last(), DesignRequest.id, DesignRequestItem.seq)
    ).all():
        task = die.active_die(db, lay.id)  # 판마다 목형 작업 하나 (생략·폐기 제외)
        if task is not None:
            seen_tasks.add(task.id)
        out.append(DieRow(lay, req, ri, task, tools.tool(db, lay.id, "MD")))
    # 의뢰 없는 목형: 생산 확정 Job의 목형 (발주 전·발주함·입고)
    for t in die.die_tasks(db):
        if t.id in seen_tasks or t.request_id is not None or t.status == "skipped":
            continue
        job = db.get(Job, t.job_id) if t.job_id else None
        lay = db.get(Layout, t.layout_id) if t.layout_id else (job.layout if job else None)
        if lay is None:
            continue
        if like and not any(
            like.strip("%").lower() in (x or "").lower()
            for x in (lay.code, lay.name, lay.customer.name, job.code if job else None)
        ):
            continue
        out.append(
            DieRow(
                lay,
                None,
                None,
                t,
                tools.tool(db, lay.id, "MD"),
                job.code if job else None,
                job.id if job else None,
            )
        )
    return out


def die_tab_rows(rows: list[DieRow], tab: str) -> list[DieRow]:
    if tab == "all":
        return rows
    if tab == "done":
        since = clock.now() - timedelta(days=DIE_DONE_DAYS)
        return [r for r in rows if r.stage == "done" and (r.finished_at or since) >= since]
    return [r for r in rows if r.stage == tab]


def die_counts(rows: list[DieRow]) -> dict[str, int]:
    return {t: len(die_tab_rows(rows, t)) for t in DIE_TABS}


# ================================================================ 출력실: 출력 데이터


@dataclass
class OutputRow:
    design: Design
    layouts: list[Layout]
    cips: dict[int, CipData]

    @property
    def cip_missing(self) -> list[Layout]:
        return [
            lay for lay in self.layouts if lay.id not in self.cips or not self.cips[lay.id].data
        ]

    @property
    def done(self) -> bool:
        return bool(self.design.proof_no) and not self.cip_missing


def output_queue(db: Session, *, show_all: bool = False) -> list[OutputRow]:
    """출력 데이터 대상: 컨펌 완료·확정 디자인 버전. 기본은 교정지 번호나 CIP가 빠진 것만."""
    rows = []
    for d in db.scalars(
        select(Design).where(Design.status.in_(rules.DESIGN_USABLE)).order_by(Design.code)
    ):
        cips = {
            c.layout_id: c for c in db.scalars(select(CipData).where(CipData.design_id == d.id))
        }
        row = OutputRow(d, design_layouts(db, d), cips)
        if show_all or not row.done:
            rows.append(row)
    return sorted(rows, key=lambda r: (r.done, r.design.code))


# ================================================================ 디자인 대장 (12/17)


@dataclass
class RegisterRow:
    design: Design
    current: bool  # 그 품목의 사용 중 버전 (최신 컨펌·확정)
    versions: int  # 그 품목의 컨펌·확정 버전 수


def design_register(
    db: Session, *, q: str | None = None, show_all: bool = False
) -> list[RegisterRow]:
    """디자인 대장: 컨펌·확정된 디자인 버전 (목형 대장처럼 품목별 기록). 기본은 품목마다
    사용 중 버전 하나, show_all이면 지난 버전까지. q: 디자인 코드·품목 코드·품목명·고객명."""
    stmt = (
        select(Design)
        .join(Item, Design.item_id == Item.id)
        .outerjoin(Customer, Item.customer_id == Customer.id)
        .where(Design.status.in_(rules.DESIGN_USABLE))
    )
    if q and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            Design.code.ilike(like)
            | Item.code.ilike(like)
            | Item.name.ilike(like)
            | Customer.name.ilike(like)
        )
    designs = list(db.scalars(stmt.order_by(Item.code, Design.version.desc())).unique())
    latest: dict[int, int] = {}
    count: dict[int, int] = {}
    for d in designs:
        latest.setdefault(d.item_id, d.id)
        count[d.item_id] = count.get(d.item_id, 0) + 1
    return [
        RegisterRow(d, latest[d.item_id] == d.id, count[d.item_id])
        for d in designs
        if show_all or latest[d.item_id] == d.id
    ]


def orders_of_designs(db: Session, design_ids: list[int]) -> dict[int, list[tuple[int, str]]]:
    """디자인 대장 「쓰인 곳」 (12/25): 디자인 id → 그 디자인으로 받은 수주 (id, 코드)."""
    from app.domain.sales.models import SalesOrder, SalesOrderLine

    out: dict[int, list[tuple[int, str]]] = {}
    if not design_ids:
        return out
    for did, oid, code in db.execute(
        select(SalesOrderLine.design_id, SalesOrder.id, SalesOrder.code)
        .join(SalesOrder, SalesOrder.id == SalesOrderLine.order_id)
        .where(SalesOrderLine.design_id.in_(design_ids))
        .distinct()
        .order_by(SalesOrder.code.desc())
    ):
        if did is not None:
            out.setdefault(did, []).append((oid, code))
    return out
