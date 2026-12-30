"""디자인부 업무 화면 (12/14): 디자인실·목형실·출력실이 품목 정보의 상태를 관리한다.

- 디자인실: 디자인 의뢰·버전·검토와 함께 **인쇄 사양 확정**, 디자인 대장
- 목형실: **칼선 작업**(칼선 의뢰 → 구성·칼사이즈·시트 크기 → 칼선 확정, 12/29), 칼선 대장,
  **목형 작업**(목형 의뢰 → 발주 → 입고), 목형 대장
- 출력실: 디자인 버전마다 교정지 번호·별색 데이터, 판 구성 × 디자인 버전마다 CIP

기준정보 품목 화면에서는 상태만 보여 주고 이 화면으로 연결한다. 목형은 판 구성에 붙어 있으므로
품목의 목형은 "품목이 들어간 판 구성 → 그 목형 작업·목형"으로 보여 준다.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core import clock
from app.domain.masterdata import dielines, tools
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata.models import (
    Asset,
    Customer,
    Dieline,
    DielineSet,
    Item,
    Layout,
    LayoutLine,
)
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
            return "칼선 확정 전"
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


# ================================================================ 목형실: 칼선 작업 (12/29)
# 칼선 의뢰의 칼선마다 한 줄. 의뢰 → 접수 → 작업(박스 칼선 도면, 판배열: 박스·조·시트·칼사이즈·
# 합판 도면) → 칼선 확정.
# 목형은 없어도 확정한다 (목형 제작은 아래 목형 작업에서 따로).

DL_TABS = {"new": "새 의뢰", "working": "작업 중", "done": "확정", "all": "전체"}
DL_DONE_DAYS = 30
DL_STAGE = {"new": "새 의뢰", "working": "작업 중", "done": "확정"}


@dataclass
class DielineRow:
    dieline: DielineSet  # 칼선
    request: DesignRequest
    ri: DesignRequestItem

    @property
    def stage(self) -> str:
        if self.request.status == "submitted":
            return "new"
        if self.dieline.status == "confirmed":
            return "done"
        return "working"

    @property
    def stage_label(self) -> str:
        return DL_STAGE[self.stage]

    @property
    def blank_missing(self) -> bool:
        """작업 중인데 판배열이 없거나 칼사이즈 없는 판배열이 있다."""
        dls = dielines.live(self.dieline)
        return self.stage == "working" and (
            not dls or any(not (dl.blank_length and dl.blank_width) for dl in dls)
        )

    @property
    def url(self) -> str:
        return f"/design/dielines/{self.dieline.id}?ri={self.ri.id}"


def dieline_rows(db: Session, q: str | None = None) -> list[DielineRow]:
    """칼선 작업 목록의 모든 줄 (탭 나누기 전). 같은 칼선이 의뢰 여러 건에 있으면 의뢰마다 한 줄."""
    stmt = (
        select(DesignRequest, DesignRequestItem, DielineSet)
        .join(DesignRequestItem, DesignRequestItem.request_id == DesignRequest.id)
        .join(DielineSet, DielineSet.id == DesignRequestItem.dieline_set_id)
        .outerjoin(Customer, Customer.id == DielineSet.customer_id)
        .where(
            DesignRequest.kind == "die",
            DesignRequest.status.in_(("submitted", "accepted", "working", "confirmed")),
            DielineSet.status != "stopped",
        )
    )
    if q and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                DesignRequest.code.ilike(like),
                DielineSet.code.ilike(like),
                DielineSet.name.ilike(like),
                Customer.name.ilike(like),
            )
        )
    return [
        DielineRow(dl, req, ri)
        for req, ri, dl in db.execute(
            stmt.order_by(
                DesignRequest.due_date.nulls_last(), DesignRequest.id, DesignRequestItem.seq
            )
        ).all()
    ]


def dieline_tab_rows(rows: list[DielineRow], tab: str) -> list[DielineRow]:
    if tab == "all":
        return rows
    if tab == "done":
        since = clock.now() - timedelta(days=DL_DONE_DAYS)
        return [r for r in rows if r.stage == "done" and (r.dieline.confirmed_at or since) >= since]
    return [r for r in rows if r.stage == tab]


def dieline_counts(rows: list[DielineRow]) -> dict[str, int]:
    return {t: len(dieline_tab_rows(rows, t)) for t in DL_TABS}


# ================================================================ 목형실: 목형 작업 (12/29)
# 목형 제작만 (판배열마다): 의뢰(판배열에 목형 의뢰, 생산 확정 Job의 목형) → 발주(목형실,
# 판배열 잠김) → 입고(생산관리) → 목형 대장·판배열에 연결. 칼선 확정은 칼선 작업에서.

DIE_TABS = {"request": "의뢰", "waiting": "입고 대기", "done": "끝", "all": "전체"}
DIE_DONE_DAYS = 30
DIE_STAGE = {"request": "의뢰", "waiting": "입고 대기", "done": "끝"}


@dataclass
class DieRow:
    dieline: Dieline  # 판배열
    task: PrepTask | None  # 목형 작업 (발주)
    asset: Asset | None  # 판배열에 연결된 목형
    job_code: str | None = None  # 출처가 생산 확정 Job일 때
    job_id: int | None = None

    @property
    def stage(self) -> str:
        if self.task is not None and self.task.status == "done":
            return "done"
        if self.task is not None and self.task.ordered_at is not None:
            return "waiting"
        if self.asset is not None and self.task is None:
            return "done"  # 기존 목형 연결
        return "request"

    @property
    def stage_label(self) -> str:
        return DIE_STAGE[self.stage]

    @property
    def finished_at(self) -> datetime | None:
        if self.task is not None and self.task.done_at is not None:
            return self.task.done_at
        return self.dieline.die_requested_at

    @property
    def url(self) -> str:
        return f"/design/dielines/{self.dieline.set_id}#dl-{self.dieline.id}"


def die_rows(db: Session, q: str | None = None) -> list[DieRow]:
    """목형 작업 목록의 모든 줄: 목형을 의뢰한 판배열 + 목형 작업(발주·입고)이 있는 판배열."""
    ids: list[int] = []
    for dl_id in db.scalars(
        select(Dieline.id)
        .where(Dieline.die_requested_at.is_not(None), Dieline.status != "stopped")
        .order_by(Dieline.die_requested_at)
    ):
        ids.append(dl_id)
    for t in die.die_tasks(db):
        dl_id = die.dieline_id_of(db, t)
        if dl_id is not None and dl_id not in ids and t.status != "skipped":
            ids.append(dl_id)
    like = q.strip().lower() if q and q.strip() else None
    out: list[DieRow] = []
    for dl_id in ids:
        dl = db.get(Dieline, dl_id)
        if dl is None or dl.status == "stopped":
            continue
        task = die.active_die(db, dieline_id=dl.id)
        job = db.get(Job, task.job_id) if task is not None and task.job_id else None
        if like and not any(
            like in (x or "").lower()
            for x in (dl.code, dl.name, dl.set.name, dl.customer.name, job.code if job else None)
        ):
            continue
        out.append(
            DieRow(
                dl,
                task,
                dielines.die(db, dl),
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


# 교정지 · CIP (12/25 출력 메뉴 정리): 출력 작업(소부) 다음에 교정지·CIP를 따로, 같은 모양
# (탭 = 입력 전 · 입력 완료 · 전체, 줄 안에서 바로 넣기). 대상은 컨펌 완료·확정 디자인 버전.

OUTPUT_TABS = {"todo": "입력 전", "done": "입력 완료", "all": "전체"}


def _usable_designs(db: Session, q: str | None) -> list[Design]:
    stmt = (
        select(Design)
        .join(Item, Design.item_id == Item.id)
        .outerjoin(Customer, Item.customer_id == Customer.id)
        .where(Design.status.in_(rules.DESIGN_USABLE))
    )
    if q and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                Design.code.ilike(like),
                Item.code.ilike(like),
                Item.name.ilike(like),
                Customer.name.ilike(like),
                Design.proof_no.ilike(like),
            )
        )
    return list(db.scalars(stmt.order_by(Design.code)).unique())


def proof_rows(db: Session, q: str | None = None) -> list[Design]:
    """교정지: 디자인 버전마다 교정지 번호·별색 데이터. 입력 전(교정지 번호 없음) 먼저."""
    return sorted(_usable_designs(db, q), key=lambda d: (bool(d.proof_no), d.code))


@dataclass
class CipRow:
    design: Design
    layout: Layout
    cip: CipData | None

    @property
    def done(self) -> bool:
        return self.cip is not None and bool(self.cip.data)


def cip_rows(db: Session, q: str | None = None) -> list[CipRow]:
    """CIP: 판배열(판 × 디자인 버전)마다 한 줄. 판 코드·이름으로도 찾는다."""
    like = q.strip().lower() if q and q.strip() else None
    designs = _usable_designs(db, None) if like else _usable_designs(db, q)
    out = []
    for d in designs:
        cips = {
            c.layout_id: c for c in db.scalars(select(CipData).where(CipData.design_id == d.id))
        }
        for lay in design_layouts(db, d):
            row = CipRow(d, lay, cips.get(lay.id))
            if like and not any(
                like in (x or "").lower()
                for x in (
                    d.code,
                    d.item.code,
                    d.item.name,
                    d.item.customer.name if d.item.customer else None,
                    lay.code,
                    lay.name,
                    row.cip.data if row.cip else None,
                )
            ):
                continue
            out.append(row)
    return sorted(out, key=lambda r: (r.done, r.design.code, r.layout.code))


def output_tab[T](rows: list[T], tab: str, done: Callable[[T], bool]) -> list[T]:
    if tab == "todo":
        return [r for r in rows if not done(r)]
    if tab == "done":
        return [r for r in rows if done(r)]
    return rows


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
    """디자인 대장 「쓰인 곳」 (12/25): 디자인 id → 그 디자인으로 받은 고객 발주 (id, 코드)."""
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
