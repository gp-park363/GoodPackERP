"""화면 구성 v2 상태 지표 (docs/화면 구성 v2.md).

- 대메뉴 지표: 제목과 오른쪽 버튼 사이. 그 부서가 처리할 일 (탭에 걸쳐). 누르면 그 탭 목록을 걸러서,
  1건이면 그 건을 오른쪽 패널로 연다.
- 탭 지표: 탭 줄 오른쪽. 지금 탭 목록의 상태별 건수(state)와 주의(flag). 누르면 목록을 그 조건으로.
- 화면을 먼저 그리고 지표는 따로 불러온다 (/ui/stats/*). 계산 결과는 잠깐(TTL) 재사용한다.
- 대메뉴·탭을 더하려면 MENU_STATS·TAB_STATS에 줄을 더한다.
- 목록 화면 판단(위험·확인 표시)은 라우터 함수를 그대로 쓴다 (라우터가 templating을 거쳐 이 모듈을
  부르므로 함수 안에서 가져온다).
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import timedelta
from time import monotonic
from typing import Any
from urllib.parse import urlencode

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import clock
from app.core.config import get_settings
from app.domain.costing import period
from app.domain.costing import permissions as cost_perm
from app.domain.costing.models import CLOSE_STEPS, MonthClose, Settlement
from app.domain.masterdata import permissions as md_perm
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata.models import Customer, Item, Layout
from app.domain.material import permissions as mat_perm
from app.domain.material import service as mat
from app.domain.material.models import PurchaseOrder
from app.domain.mes import permissions as mes_perm
from app.domain.mes import rules as mes_rules
from app.domain.mes import service as mes
from app.domain.mes.models import OutsourceOrder
from app.domain.production import permissions as prod_perm
from app.domain.production import planning
from app.domain.production.models import Job
from app.domain.sales import design_dept
from app.domain.sales import permissions as sales_perm
from app.domain.sales import rules as sales_rules
from app.domain.sales import service as sales_svc
from app.domain.sales.models import Design, DesignRequest, DesignRequestItem, Quote, SalesOrder
from app.domain.shipping import permissions as ship_perm
from app.domain.shipping import service as shipping
from app.domain.shipping.models import Shipment

TTL_SECONDS = 60


@dataclass(frozen=True)
class Stat:
    label: str
    count: int
    path: str  # 목록 주소
    params: tuple[tuple[str, str], ...] = ()  # 목록 필터
    tone: str = ""  # crit(위험) · warn(주의) · info(진행) · ""(보통)
    group: str = "state"  # 탭 지표: state(상태 분포) / flag(주의)
    only: str | None = None  # 1건일 때 그 건 상세 주소 (대메뉴 지표 → 패널로)
    active: bool = False
    # 대메뉴 지표: 이 지표만 따로 필요한 권한 (탭마다 권한이 다른 대메뉴). 여럿이면 하나라도
    perm: str | tuple[str, ...] | None = None
    text: str | None = None  # 건수 대신 보일 글 (예: 마감 2/5 단계)

    @property
    def href(self) -> str:
        q = dict(self.params)
        if self.count == 1 and self.only:
            q["panel"] = self.only
        return self.path + (f"?{urlencode(q)}" if q else "")


# ------------------------------------------------------------ 잠깐 재사용 (요청마다 다시 세지 않게)

_cache: dict[str, tuple[float, Any]] = {}


def cached[T](key: str, fn: Callable[[], T]) -> T:
    if get_settings().env == "test":  # 테스트는 트랜잭션마다 데이터가 다르다
        return fn()
    hit = _cache.get(key)
    now = monotonic()
    if hit and hit[0] > now:
        return hit[1]
    value = fn()
    _cache[key] = (now + TTL_SECONDS, value)
    return value


def _count_one(db: Session, model: Any, *where: Any) -> tuple[int, int | None]:
    """(건수, 1건이면 그 id)."""
    count = db.scalar(select(func.count()).select_from(model).where(*where)) or 0
    one = db.scalar(select(model.id).where(*where)) if count == 1 else None
    return count, one


def _by_status(db: Session, col: Any, *where: Any) -> dict[str, int]:
    stmt = select(col, func.count()).where(*where).group_by(col)
    return {s: n for s, n in db.execute(stmt).all()}


def _one(path: str, ids: list[int]) -> str | None:
    return f"{path}/{ids[0]}" if len(ids) == 1 else None


# ------------------------------------------------------------ 견적·디자인·수주


def _order_flags(db: Session) -> dict[str, list[int]]:
    """진행 중 수주(목록 기본과 같은 범위)의 위험 표시별 수주 id."""

    def build() -> dict[str, list[int]]:
        stmt = (
            select(SalesOrder)
            .join(Customer)
            .where(SalesOrder.status != "cancelled")
            .order_by(SalesOrder.due_date.nulls_last(), SalesOrder.id.desc())
            .limit(300)
        )
        out: dict[str, list[int]] = {}
        for o in db.scalars(stmt).unique():
            for f in sales_svc.order_flags(db, o):
                out.setdefault(f, []).append(o.id)
        return out

    return cached("sales.order_flags", build)


def _sales_menu(db: Session) -> list[Stat]:
    def build() -> list[Stat]:
        qn, qid = _count_one(db, Quote, Quote.status == "draft")
        risk = _order_flags(db).get("risk", [])
        return [
            Stat(
                "견적 제출 대기",
                qn,
                "/sales/quotes",
                (("status", "draft"),),
                "info",
                only=f"/sales/quotes/{qid}" if qid else None,
            ),
            Stat(
                "납기 위험",
                len(risk),
                "/sales/orders",
                (("flag", "risk"),),
                "crit",
                only=f"/sales/orders/{risk[0]}" if len(risk) == 1 else None,
            ),
        ]

    return cached("menu.sales", build)


def _quotes_tab(db: Session) -> list[Stat]:
    def build() -> list[Stat]:
        n = _by_status(db, Quote.status)
        p = "/sales/quotes"
        out = [Stat("전체", sum(n.values()), p)]
        out += [
            Stat(lb, n.get(s, 0), p, (("status", s),)) for s, lb in sales_rules.QUOTE_STATUS.items()
        ]
        return out

    return cached("tab.quotes", build)


def _requests_tab_of(db: Session, kind: str) -> list[Stat]:
    def build() -> list[Stat]:
        n = _by_status(db, DesignRequest.status, DesignRequest.kind == kind)
        p = "/sales/requests" if kind == "design" else "/sales/requests/die"
        active = sum(n.get(s, 0) for s in sales_rules.REQUEST_ACTIVE)
        out = [Stat("진행 중", active, p)]
        out += [
            Stat(lb, n.get(s, 0), p, (("status", s),))
            for s, lb in sales_rules.REQUEST_STATUS.items()
            if s != "returned"
        ]
        out.append(Stat("전체", sum(n.values()), p, (("status", ""),)))
        if kind == "design":
            out.append(
                Stat(
                    "보완 요청", n.get("returned", 0), p, (("status", "returned"),), "warn", "flag"
                )
            )
        return out

    return cached(f"tab.requests.{kind}", build)


def _requests_tab(db: Session) -> list[Stat]:
    return _requests_tab_of(db, "design")


def _die_requests_tab(db: Session) -> list[Stat]:
    return _requests_tab_of(db, "die")


def _designs_tab(db: Session, designer_id: int | None = None) -> list[Stat]:
    """디자인 작업 목록 탭 (12/25): 새 의뢰 · 작업 중 · 컨펌 대기 · 확정 대기 · 끝 · 전체.
    designer_id를 주면 그 사람에게 할당된 디자인 작업만 센다 (목록 '내 작업', 12/15).
    새 의뢰는 아직 담당이 없어 모두 센다."""

    def build() -> list[Stat]:
        where = [Design.designer_id == designer_id] if designer_id is not None else []
        n = _by_status(db, Design.status, *where)
        since = clock.now() - timedelta(days=sales_rules.DESIGN_DONE_DAYS)
        done = (
            db.scalar(
                select(func.count()).where(
                    Design.status.in_(sales_rules.DESIGN_TAB_STATUS["done"]),
                    Design.updated_at >= since,
                    *where,
                )
            )
            or 0
        )
        new = (
            db.scalar(
                select(func.count())
                .select_from(DesignRequestItem)
                .join(DesignRequest, DesignRequest.id == DesignRequestItem.request_id)
                .where(DesignRequest.kind == "design", DesignRequest.status == "submitted")
            )
            or 0
        )
        p = "/sales/designs"
        out = [Stat("새 의뢰", new, p, (("tab", "new"),), "warn" if new else "")]
        for t, lb in sales_rules.DESIGN_TABS.items():
            if t in ("new", "all"):
                continue
            c = done if t == "done" else sum(n.get(s, 0) for s in sales_rules.DESIGN_TAB_STATUS[t])
            out.append(Stat(lb, c, p, (("tab", t),)))
        out.append(Stat("전체", sum(n.values()), p, (("tab", "all"),)))
        out.append(
            Stat(
                "수정 요청",
                n.get("revision", 0),
                p,
                (("tab", "all"), ("status", "revision")),
                "warn",
                "flag",
            )
        )
        return out

    return cached(f"tab.designs.{designer_id or 'all'}", build)


ORDER_FLAG_LABELS = {
    "risk": "납기 위험",
    "design": "디자인 대기",
    "design_late": "컨펌 기한 지남",
    "hold": "보류",
}
FLAG_TONE = {"risk": "crit", "design_late": "crit", "design": "warn", "hold": "warn"}


def _orders_tab(db: Session) -> list[Stat]:
    def build() -> list[Stat]:
        n = _by_status(db, SalesOrder.status)
        p = "/sales/orders"
        out = [Stat("진행 중", sum(v for s, v in n.items() if s != "cancelled"), p)]
        out += [
            Stat(lb, n.get(s, 0), p, (("status", s),)) for s, lb in sales_rules.ORDER_STATUS.items()
        ]
        out.append(Stat("전체", sum(n.values()), p, (("status", "all"),)))
        flags = _order_flags(db)
        out += [
            Stat(lb, len(flags.get(f, [])), p, (("flag", f),), FLAG_TONE[f], "flag")
            for f, lb in ORDER_FLAG_LABELS.items()
        ]
        return out

    return cached("tab.orders", build)


# ------------------------------------------------------------ 기준정보


def _md_menu(db: Session) -> list[Stat]:
    def build() -> list[Stat]:
        active = Item.is_active.is_(True) & (Item.status != "quote")  # 견적품 제외 (12/17)
        inc, iid = _count_one(db, Item, active, Item.is_incomplete.is_(True))
        items = "/masterdata/items"
        return [
            Stat("미완 품목", inc, items, (("incomplete", "true"),), "warn",
                 only=f"{items}/{iid}" if iid else None),
        ]  # fmt: skip

    return cached("menu.md", build)


def _dies_tab(db: Session) -> list[Stat]:
    """목형 작업 목록 탭 (12/25): 새 의뢰 · 작업 중 · 입고 대기 · 끝 · 전체 + 주의."""
    from app.domain.production import die

    def build() -> list[Stat]:
        rows = design_dept.die_rows(db)
        n = design_dept.die_counts(rows)
        p = "/design/dies"
        out = [
            Stat(lb, n[t], p, (("tab", t),), "warn" if t == "new" and n[t] else "")
            for t, lb in design_dept.DIE_TABS.items()
        ]
        out.append(
            Stat(
                "칼사이즈 없음",
                sum(1 for r in rows if r.blank_missing),
                p,
                (("tab", "working"),),
                "warn",
                "flag",
            )
        )
        ln = (
            db.scalar(
                select(func.count()).where(Layout.is_active.is_(True), Layout.status == "draft")
            )
            or 0
        )
        out.append(
            Stat(
                "판 확정 대기",
                ln,
                "/masterdata/layouts",
                (("status", "draft"), ("quote", "on")),
                "info",
                "flag",
            )
        )
        out.append(
            Stat(
                "목형비 결정",
                len(die.pending_cost_decisions(db)),
                p,
                (("tab", "cost"),),
                "warn",
                "flag",
            )
        )
        return out

    return cached("tab.dies", build)


def _output_tabs(path: str, done: int, total: int) -> list[Stat]:
    labels = design_dept.OUTPUT_TABS
    return [
        Stat(
            labels["todo"], total - done, path, (("tab", "todo"),), "warn" if total - done else ""
        ),
        Stat(labels["done"], done, path, (("tab", "done"),)),
        Stat(labels["all"], total, path, (("tab", "all"),)),
    ]


def _proofs_tab(db: Session) -> list[Stat]:
    """교정지 탭 (12/25): 입력 전 · 입력 완료 · 전체."""

    def build() -> list[Stat]:
        rows = design_dept.proof_rows(db)
        return _output_tabs("/design/proofs", sum(1 for d in rows if d.proof_no), len(rows))

    return cached("tab.proofs", build)


def _cip_tab(db: Session) -> list[Stat]:
    """CIP 탭 (12/25): 입력 전 · 입력 완료 · 전체."""

    def build() -> list[Stat]:
        rows = design_dept.cip_rows(db)
        return _output_tabs("/design/cip", sum(1 for r in rows if r.done), len(rows))

    return cached("tab.cip", build)


def _output_menu(db: Session) -> list[Stat]:
    """디자인 메뉴의 출력(출력실) (12/16): 오늘까지 해야 할 소부 (지난 것 포함)."""

    def build() -> list[Stat]:
        today = clock.today()
        plates = [
            r
            for r in planning.plate_list(db)
            if r.wo.status != "done" and r.need_at.date() <= today
        ]
        return [Stat("오늘 소부", len(plates), "/production/plates", (), "info")]

    return cached("menu.output", build)


def _design_dept_menu(db: Session) -> list[Stat]:
    """디자인 대메뉴 위 지표 셋 (12/26): 새 디자인 의뢰 · 새 목형 의뢰 · 오늘까지 출력(소부).
    컨펌 대기·목형 작업 중·입고 대기·판 확정 대기 등은 각 메뉴 탭 줄 오른쪽에서 본다."""

    def build() -> list[Stat]:
        dn, did = _count_one(
            db, DesignRequest, DesignRequest.kind == "design", DesignRequest.status == "submitted"
        )
        mn, mid = _count_one(
            db, DesignRequest, DesignRequest.kind == "die", DesignRequest.status == "submitted"
        )
        out = _output_menu(db)[0]
        return [
            Stat("디자인 의뢰", dn, "/sales/designs", (("tab", "new"),), "warn",
                 only=f"/sales/requests/{did}" if did else None),
            Stat("목형 의뢰", mn, "/design/dies", (("tab", "new"),), "warn",
                 only=f"/sales/requests/{mid}" if mid else None),
            Stat("출력 작업", out.count, out.path, (), "info"),
        ]  # fmt: skip

    return cached("menu.design_dept", build)


def _plates_tab(db: Session) -> list[Stat]:
    """출력 작업 탭 (12/26): 오늘까지 할 소부 (지난 것 포함)."""
    n = _output_menu(db)[0].count
    return [Stat("오늘까지 소부", n, "/production/plates", (), "warn" if n else "")]


def _items_tab(db: Session, category: str | None = None) -> list[Stat]:
    """품목 탭 지표. 분류 하위 메뉴(품목 대장 › 완제품 등, 12/17)면
    그 분류만 세고 링크도 그 분류로."""

    def build() -> list[Stat]:
        # 견적품은 영업 › 견적품에서 본다: 기준정보 품목 목록·지표에서 뺀다 (12/17)
        scope = Item.status != "quote"
        if category:
            scope = scope & (Item.category == category)
        on = db.scalar(select(func.count()).where(scope, Item.is_active)) or 0
        off = db.scalar(select(func.count()).where(scope, Item.is_active.is_(False))) or 0
        p = "/masterdata/items"
        cat: tuple[tuple[str, str], ...] = (("category", category),) if category else ()
        inc = db.scalar(select(func.count()).where(scope, Item.is_active, Item.is_incomplete)) or 0
        out = [
            Stat(md_rules.ITEM_USE["on"], on, p, cat),  # 목록 기본
            Stat(md_rules.ITEM_USE["off"], off, p, (*cat, ("use", "off"))),
        ]
        out.append(Stat("미완", inc, p, (*cat, ("incomplete", "true")), "warn", "flag"))
        return out

    return cached(f"tab.items.{category or 'all'}", build)


def _layouts_tab(db: Session) -> list[Stat]:
    def build() -> list[Stat]:
        # 판 대장 (12/24): 정식 코드 판만 센다. 견적 판(임시 코드)은 따로
        n = _by_status(db, Layout.status, Layout.code_pending.is_(False))
        p = "/masterdata/layouts"
        out = [Stat("전체", sum(n.values()), p)]
        out += [
            Stat(lb, n.get(s, 0), p, (("status", s),)) for s, lb in md_rules.LAYOUT_STATUS.items()
        ]
        quote = _by_status(db, Layout.status, Layout.code_pending.is_(True))
        live = sum(v for k, v in quote.items() if k != "stopped")
        out.append(Stat("견적 판", live, p, (("quote", "on"), ("status", "draft")), "info"))
        return out

    return cached("tab.layouts", build)


# ------------------------------------------------------------ 생산관리 Job·자재구매


def _job_risks(db: Session) -> dict[str, list[int]]:
    """진행 중 Job(목록 기본 범위)의 위험별 Job id: late 납기 위험 · waiting 자재 확약 대기."""
    from app.web.erp.routers.jobs import job_risk

    def build() -> dict[str, list[int]]:
        stmt = (
            select(Job)
            .join(SalesOrder)
            .where(planning.job_live())
            .order_by(Job.due_date.nulls_last(), Job.code)
            .limit(300)
        )
        out: dict[str, list[int]] = {}
        for j in db.scalars(stmt).unique():
            if r := job_risk(j):
                out.setdefault(r, []).append(j.id)
        return out

    return cached("jobs.risks", build)


def _po_flags(db: Session) -> dict[str, list[int]]:
    """진행 중 발주의 확인 표시별 발주 id (발주 목록 attention과 같다)."""
    from app.web.erp.routers.purchase import attention

    def build() -> dict[str, list[int]]:
        stmt = (
            select(PurchaseOrder)
            .where(PurchaseOrder.status.in_(("draft", "sent")))
            .order_by(PurchaseOrder.id.desc())
            .limit(300)
        )
        now = clock.now()
        out: dict[str, list[int]] = {}
        for po in db.scalars(stmt).unique():
            for f in attention(db, po, now):
                out.setdefault(f, []).append(po.id)
        return out

    return cached("po.flags", build)


def _late_receipts(db: Session) -> int:
    today = clock.today()
    return cached(
        "receipts.late",
        lambda: sum(
            1 for d in mat.expected_receipts(db) if d.confirmed_date and d.confirmed_date < today
        ),
    )


def _sub_short(db: Session) -> int:
    from app.domain.material import manual

    return cached("subs.short", lambda: sum(1 for r in manual.stock_rows(db, "sub") if r.short > 0))


def _purchase_menu(db: Session) -> list[Stat]:
    """자재구매 (12/16)."""
    over = _po_flags(db).get("overdue", [])
    return [
        Stat("회신 기한 지남", len(over), "/purchase/orders", (("flag", "overdue"),), "crit",
             only=_one("/purchase/orders", over), perm=mat_perm.VIEW),
        Stat("입고 지연", _late_receipts(db), "/purchase/receiving", (("late", "true"),), "warn",
             perm=mat_perm.VIEW),
        Stat("부자재 부족", _sub_short(db), "/purchase/subs/stock", (("short", "true"),),
             "warn", perm=(mat_perm.VIEW, mat_perm.SUB_VIEW)),
    ]  # fmt: skip


def _group_po_ids(db: Session, group: str) -> set[int]:
    """그 구분(원지·원단 / 부자재·부속품) 품목이 한 줄이라도 든 발주서 id."""
    from app.domain.material import manual
    from app.domain.material.models import PurchaseOrderLine

    cats = manual.GROUPS[group][1]
    return cached(
        f"po.group.{group}",
        lambda: set(
            db.scalars(
                select(PurchaseOrderLine.po_id)
                .join(Item, Item.id == PurchaseOrderLine.item_id)
                .where(Item.category.in_(cats))
                .distinct()
            )
        ),
    )


JOB_FLAGS = {
    "risk": ("late", "납기 위험", "crit"),
    "waiting": ("waiting", "자재 확약 대기", "warn"),
}


def _jobs_tab(db: Session) -> list[Stat]:
    def build() -> list[Stat]:
        n = _by_status(db, Job.status)
        p = "/production/jobs"
        risks = _job_risks(db)
        out = [
            Stat(
                "진행 중", db.scalar(select(func.count(Job.id)).where(planning.job_live())) or 0, p
            ),
            Stat("전체", sum(n.values()), p, (("view", "all"),)),
        ]
        out += [
            Stat(lb, len(risks.get(r, [])), p, (("view", v),), tone, "flag")
            for v, (r, lb, tone) in JOB_FLAGS.items()
        ]
        return out

    return cached("tab.jobs", build)


PO_FLAG_TONE = {"draft": "info", "overdue": "crit", "waiting": "warn", "buyer": "warn"}


def _pos_tab(db: Session, group: str | None = None) -> list[Stat]:
    from app.web.erp.routers.purchase import ATTENTION, GROUP_BASE, VIEWS

    def build() -> list[Stat]:
        flags = _po_flags(db)
        p = GROUP_BASE[group] if group else "/purchase/orders"
        where: list[Any] = []
        if group:
            ids = _group_po_ids(db, group)
            flags = {f: [i for i in v if i in ids] for f, v in flags.items()}
            where = [PurchaseOrder.id.in_(ids)]
        attn = {i for f in ("draft", "overdue", "buyer") for i in flags.get(f, [])}
        out = [Stat(VIEWS["attention"], len(attn), p)]
        n = _by_status(db, PurchaseOrder.status, *where)
        out += [
            Stat(VIEWS["open"], n.get("draft", 0) + n.get("sent", 0), p, (("view", "open"),)),
            Stat(VIEWS["all"], sum(n.values()), p, (("view", "all"),)),
        ]
        out += [
            Stat(lb, len(flags.get(f, [])), p, (("flag", f),), PO_FLAG_TONE[f], "flag")
            for f, (lb, _c) in ATTENTION.items()
        ]
        return out

    return cached(f"tab.pos.{group or 'all'}", build)


def _receiving_tab(db: Session, group: str | None = None) -> list[Stat]:
    from app.domain.material import manual
    from app.domain.material.models import PurchaseOrderLine
    from app.web.erp.routers.purchase import GROUP_BASE

    if group is None:
        p = "/purchase/receiving"
        return [
            Stat("입고 예정", len(mat.expected_receipts(db)), p),
            Stat("지연", _late_receipts(db), p, (("late", "true"),), "crit", "flag"),
        ]
    p = GROUP_BASE[group] + "/receiving"
    today = clock.today()
    rows = [
        d
        for d in mat.expected_receipts(db)
        if (ln := db.get(PurchaseOrderLine, d.line_id)) and manual.line_in_group(ln, group)
    ]
    late = sum(1 for d in rows if d.confirmed_date and d.confirmed_date < today)
    return [
        Stat("입고 예정", len(rows), p),
        Stat("지연", late, p, (("late", "true"),), "crit", "flag"),
    ]


def _sub_stock_tab(db: Session) -> list[Stat]:
    from app.domain.material import manual

    p = "/purchase/subs/stock"
    return [
        Stat("전체", len(manual.items(db, "sub")), p),
        Stat("부족", _sub_short(db), p, (("short", "true"),), "warn", "flag"),
    ]


# ------------------------------------------------------------ 작업계획·작업지시


def _late_outsource(db: Session) -> list[int]:
    return list(
        db.scalars(
            select(OutsourceOrder.id).where(
                OutsourceOrder.status.notin_(("done", "cancelled")),
                OutsourceOrder.required_date < clock.today(),
            )
        )
    )


def _plan_menu(db: Session) -> list[Stat]:
    """생산관리 (12/16): Job·작업계획·외주 발주."""

    def build() -> list[Stat]:
        unplanned = planning.unplanned_count(db)
        risks = _job_risks(db)
        late, waiting = risks.get("late", []), risks.get("waiting", [])
        os_late = _late_outsource(db)
        J = prod_perm.JOB_VIEW
        return [
            Stat("납기 위험 Job", len(late), "/production/jobs", (("view", "risk"),), "crit",
                 only=_one("/production/jobs", late), perm=J),
            Stat("계획 대기", unplanned, "/production/plan", (), "info", perm=J),
            Stat("자재 미확약", len(waiting), "/production/jobs", (("view", "waiting"),), "warn",
                 only=_one("/production/jobs", waiting), perm=J),
            Stat("외주 납기 지남", len(os_late), "/outsource/orders", (("flag", "late"),), "crit",
                 only=_one("/outsource/orders", os_late), perm=mes_perm.OS_VIEW),
        ]  # fmt: skip

    return cached("menu.plan", build)


# ------------------------------------------------------------ 생산현장


def _mes_menu(db: Session) -> list[Stat]:
    """생산현장 (12/16): 실적 입력·사내 반입."""
    from app.web.erp.routers.mes import ready_work

    def build() -> list[Stat]:
        floor = prod_perm.FLOOR_VIEW
        return [
            Stat("지금 할 작업", len(ready_work(db)), "/mes", (), "info", perm=floor),
            Stat("반입 대기", len(mes.moves(db, inhouse=True)), "/mes/moves", (), "warn",
                 perm=(floor, mes_perm.MOVE_RECEIVE)),
        ]  # fmt: skip

    return cached("menu.mes", build)


OS_OPEN = ("draft", "sent", "accepted", "adjust", "rejected")


def _os_tab(db: Session) -> list[Stat]:
    def build() -> list[Stat]:
        n = _by_status(db, OutsourceOrder.status)
        p = "/outsource/orders"
        late = db.scalar(
            select(func.count()).where(
                OutsourceOrder.status.notin_(("done", "cancelled")),
                OutsourceOrder.required_date < clock.today(),
            )
        )
        out = [Stat("진행 중", sum(v for s, v in n.items() if s not in ("done", "cancelled")), p)]
        out += [
            Stat(mes_rules.OS_STATUS[s], n.get(s, 0), p, (("status", s),))
            for s in (*OS_OPEN[:3], "done")
        ]
        out.append(Stat("전체", sum(n.values()), p, (("view", "all"),)))
        out.append(Stat("납기 지남", late or 0, p, (("flag", "late"),), "crit", "flag"))
        out += [
            Stat(mes_rules.OS_STATUS[s], n.get(s, 0), p, (("status", s),), "warn", "flag")
            for s in ("adjust", "rejected")
        ]
        return out

    return cached("tab.os", build)


# ------------------------------------------------------------ 출하


def _ship_menu(db: Session) -> list[Stat]:
    def build() -> list[Stat]:
        orders = {r.order.id for r in shipping.ready_lines(db) if r.remaining > 0}
        dn, did = _count_one(db, Shipment, Shipment.status == "draft")
        pn, pid = _count_one(
            db, Shipment, Shipment.status == "confirmed", Shipment.proof_file_id.is_(None)
        )
        p = "/shipping/shipments"
        return [
            Stat("출하 대기 수주", len(orders), "/shipping", (), "info"),
            Stat("출하 지시", dn, p, (), "info", only=f"{p}/{did}" if did else None),
            Stat("인수 증빙 대기", pn, p, (("flag", "proof"),), "warn",
                 only=f"{p}/{pid}" if pid else None),
        ]  # fmt: skip

    return cached("menu.ship", build)


def _shipments_tab(db: Session) -> list[Stat]:
    from app.web.erp.routers.shipping import STATUS

    def build() -> list[Stat]:
        n = _by_status(db, Shipment.status)
        p = "/shipping/shipments"
        proof = db.scalar(
            select(func.count()).where(
                Shipment.status == "confirmed", Shipment.proof_file_id.is_(None)
            )
        )
        return [
            Stat(STATUS["draft"], n.get("draft", 0), p),
            Stat(STATUS["confirmed"], n.get("confirmed", 0), p, (("status", "confirmed"),)),
            Stat(STATUS["cancelled"], n.get("cancelled", 0), p, (("status", "cancelled"),)),
            Stat("전체", sum(n.values()), p, (("view", "all"),)),
            Stat("인수 증빙 대기", proof or 0, p, (("flag", "proof"),), "warn", "flag"),
        ]

    return cached("tab.shipments", build)


# ------------------------------------------------------------ 재무


def _prev_month(m: str) -> str:
    y, mo = (int(x) for x in m.split("-"))
    return f"{y - 1:04d}-12" if mo == 1 else f"{y:04d}-{mo - 1:02d}"


def _cost_menu(db: Session) -> list[Stat]:
    def build() -> list[Stat]:
        drafts = list(
            db.execute(select(Settlement.id, Settlement.month).where(Settlement.status == "draft"))
        )
        first = min((m for _i, m in drafts), default=None)
        out = [
            Stat("미확정 정산", len(drafts), "/costing/settlements",
                 (("month", first),) if first else (), "warn",
                 perm=(cost_perm.SETTLE_VIEW, cost_perm.SETTLE)),
        ]  # fmt: skip
        # 지난달 마감이 안 끝났으면 지난달, 끝났으면 이번 달
        this = period.month_of(clock.today())
        for m in (_prev_month(this), this):
            mc = db.scalar(select(MonthClose).where(MonthClose.month == m))
            done = sum(1 for st in CLOSE_STEPS if mc and getattr(mc, f"{st}_at") is not None)
            if done < len(CLOSE_STEPS) or m == this:
                out.append(
                    Stat(
                        f"{int(m[5:])}월 마감",
                        len(CLOSE_STEPS) - done,
                        "/costing/close",
                        (("month", m),),
                        "info" if m == this else "warn",  # 지난달 마감이 남았으면 주의
                        text=f"{done}/{len(CLOSE_STEPS)}",
                        perm=(cost_perm.CLOSE_VIEW, cost_perm.CLOSE),
                    )
                )
                break
        return out

    return cached("menu.cost", build)


# ------------------------------------------------------------ 등록표


@dataclass(frozen=True)
class TabSpec:
    perm: str | tuple[str, ...] | None  # 여러 개면 하나라도
    defaults: dict[str, str]  # 목록 필터의 기본값 (지금 고른 지표 표시용)
    build: Callable[..., list[Stat]]
    # 담당 필터(who=mine/all)가 있는 목록: 이 권한이 있으면 기본 '내 것' (build(db, user_id))
    who_perm: str | None = None
    # 상태 지표를 목록 바로 위 필터로 (12/28 디자인·목형 작업): 탭 줄 오른쪽에는 주의 지표만
    in_list: bool = False


MENU_STATS: dict[str, tuple[str | None, Callable[[Session], list[Stat]]]] = {
    "기준정보": (md_perm.VIEW, _md_menu),
    "영업": (sales_perm.VIEW, _sales_menu),
    # 디자인 (12/26): 위에는 디자인 의뢰·목형 의뢰·출력 작업만, 나머지는 각 메뉴 탭 줄 오른쪽에
    "디자인": (sales_perm.DESIGN_VIEW, lambda db: _design_dept_menu(db)),
    "생산관리": (None, _plan_menu),
    "생산현장": (None, _mes_menu),
    "출하": (ship_perm.VIEW, _ship_menu),
    "관리": (None, _purchase_menu),  # 12/23 자재구매 → 관리. 지표마다 권한
    "경리": (None, _cost_menu),  # 12/23 재무 → 경리
}
TAB_STATS: dict[str, TabSpec] = {
    "/sales/quotes": TabSpec(sales_perm.VIEW, {"status": ""}, _quotes_tab),
    "/sales/requests": TabSpec(sales_perm.DESIGN_VIEW, {"status": "active"}, _requests_tab),
    "/sales/requests/die": TabSpec(sales_perm.DESIGN_VIEW, {"status": "active"}, _die_requests_tab),
    "/design/dies": TabSpec(sales_perm.DESIGN_VIEW, {"tab": "working"}, _dies_tab, in_list=True),
    "/design/proofs": TabSpec(sales_perm.DESIGN_VIEW, {"tab": "todo"}, _proofs_tab),
    "/design/cip": TabSpec(sales_perm.DESIGN_VIEW, {"tab": "todo"}, _cip_tab),
    "/production/plates": TabSpec(None, {}, _plates_tab),
    "/sales/designs": TabSpec(
        sales_perm.DESIGN_VIEW,
        {"tab": "working", "status": ""},
        _designs_tab,
        sales_perm.DESIGN_EDIT,
        in_list=True,
    ),
    "/sales/orders": TabSpec(sales_perm.VIEW, {"status": "", "flag": ""}, _orders_tab),
    "/masterdata/items": TabSpec(md_perm.VIEW, {"use": "on", "incomplete": ""}, _items_tab),
    # 품목 대장 › 분류 하위 메뉴 (12/17)
    **{
        f"/masterdata/items?category={c}": TabSpec(
            md_perm.VIEW,
            {"use": "on", "incomplete": ""},
            lambda db, c=c: _items_tab(db, c),
        )
        for c in md_rules.CATEGORIES
    },
    "/masterdata/layouts": TabSpec(md_perm.VIEW, {"status": "", "quote": ""}, _layouts_tab),
    "/production/jobs": TabSpec(prod_perm.JOB_VIEW, {"view": "open"}, _jobs_tab),
    "/purchase/orders": TabSpec(mat_perm.VIEW, {"view": "attention", "flag": ""}, _pos_tab),
    "/purchase/receiving": TabSpec(mat_perm.VIEW, {"late": ""}, _receiving_tab),
    # 자재구매 구분 (12/16)
    "/purchase/sheets": TabSpec(
        (mat_perm.VIEW, mat_perm.SHEET_VIEW),
        {"view": "attention", "flag": ""},
        lambda db: _pos_tab(db, "sheet"),
    ),
    "/purchase/subs": TabSpec(
        (mat_perm.VIEW, mat_perm.SUB_VIEW),
        {"view": "attention", "flag": ""},
        lambda db: _pos_tab(db, "sub"),
    ),
    "/purchase/sheets/receiving": TabSpec(
        (mat_perm.VIEW, mat_perm.SHEET_VIEW), {"late": ""}, lambda db: _receiving_tab(db, "sheet")
    ),
    # 구매 부속품 (12/24): 영업 발주, 생산관리 입고
    "/purchase/accessories": TabSpec(
        (mat_perm.VIEW, mat_perm.ACC_VIEW),
        {"view": "attention", "flag": ""},
        lambda db: _pos_tab(db, "acc"),
    ),
    "/purchase/accessories/receiving": TabSpec(
        (mat_perm.VIEW, mat_perm.ACC_VIEW), {"late": ""}, lambda db: _receiving_tab(db, "acc")
    ),
    "/purchase/subs/receiving": TabSpec(
        (mat_perm.VIEW, mat_perm.SUB_VIEW), {"late": ""}, lambda db: _receiving_tab(db, "sub")
    ),
    "/purchase/subs/stock": TabSpec(
        (mat_perm.VIEW, mat_perm.SUB_VIEW), {"short": ""}, _sub_stock_tab
    ),
    "/outsource/orders": TabSpec(
        mes_perm.OS_VIEW, {"view": "open", "status": "", "flag": ""}, _os_tab
    ),
    "/shipping/shipments": TabSpec(
        ship_perm.VIEW, {"view": "open", "status": "", "flag": ""}, _shipments_tab
    ),
}


def has_menu(label: str) -> bool:
    return label in MENU_STATS


def has_tab(href: str) -> bool:
    return href in TAB_STATS


def in_list(href: str) -> bool:
    spec = TAB_STATS.get(href)
    return spec is not None and spec.in_list


def list_filters(
    db: Session,
    href: str,
    query: dict[str, str],
    can: Callable[[str], bool],
    user_id: int | None = None,
) -> list[Stat]:
    """목록 바로 위 상태 필터 (12/28): 그 목록의 상태 지표(건수), 지금 고른 것 표시."""
    return [st for st in tab_stats(db, href, query, can, user_id) if st.group == "state"]


def menu_stats(db: Session, label: str, can: Callable[[str], bool]) -> list[Stat]:
    spec = MENU_STATS.get(label)
    if spec is None or (spec[0] and not can(spec[0])):
        return []
    return [
        st
        for st in spec[1](db)
        if not st.perm or any(can(p) for p in ((st.perm,) if isinstance(st.perm, str) else st.perm))
    ]


def who_of(query: dict[str, str], can: Callable[[str], bool], who_perm: str) -> str:
    """담당 필터: mine(나에게 할당된 것) / all. 정하지 않으면 권한이 있을 때 mine."""
    who = query.get("who", "")
    return who if who in ("mine", "all") else ("mine" if can(who_perm) else "all")


def tab_stats(
    db: Session,
    href: str,
    query: dict[str, str],
    can: Callable[[str], bool],
    user_id: int | None = None,
) -> list[Stat]:
    """지금 목록 필터(query)와 같은 지표에 active 표시."""
    spec = TAB_STATS.get(href)
    if spec is None:
        return []
    perms = (spec.perm,) if isinstance(spec.perm, str) else (spec.perm or ())
    if perms and not any(can(p) for p in perms):
        return []
    current = {k: query.get(k, d) for k, d in spec.defaults.items()}
    if spec.who_perm:  # 담당 필터: 건수도 그 범위, 지표 링크도 같은 범위로
        who = who_of(query, can, spec.who_perm)
        built = [
            replace(st, params=(*st.params, ("who", who)))
            for st in spec.build(db, user_id if who == "mine" else None)
        ]
    else:
        built = spec.build(db)
    out = []
    for st in built:
        mine = {k: dict(st.params).get(k, d) for k, d in spec.defaults.items()}
        out.append(replace(st, active=mine == current))
    return out
