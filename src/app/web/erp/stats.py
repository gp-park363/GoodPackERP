"""화면 구성 v2 상태 지표 (docs/화면 구성 v2.md).

- 대메뉴 지표: 제목과 오른쪽 버튼 사이. 그 부서가 처리할 일 (탭에 걸쳐). 누르면 그 탭 목록을 걸러서,
  1건이면 그 건을 오른쪽 패널로 연다.
- 탭 지표: 탭 줄 오른쪽. 지금 탭 목록의 상태별 건수(state)와 주의(flag). 누르면 목록을 그 조건으로.
- 화면을 먼저 그리고 지표는 따로 불러온다 (/ui/stats/*). 계산 결과는 잠깐(TTL) 재사용한다.
- 대메뉴·탭을 더하려면 MENU_STATS·TAB_STATS에 줄을 더한다. classic 화면은 쓰지 않는다.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from time import monotonic
from typing import Any
from urllib.parse import urlencode

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.domain.masterdata.models import Customer
from app.domain.sales import permissions as sales_perm
from app.domain.sales import rules as sales_rules
from app.domain.sales import service as sales_svc
from app.domain.sales.models import Design, DesignRequest, Quote, SalesOrder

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


def _by_status(db: Session, col: Any) -> dict[str, int]:
    return {s: n for s, n in db.execute(select(col, func.count()).group_by(col)).all()}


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
        rn, rid = _count_one(db, DesignRequest, DesignRequest.status == "submitted")
        dn, did = _count_one(db, Design, Design.status.in_(sales_rules.DESIGN_OPEN))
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
                "의뢰 접수 대기",
                rn,
                "/sales/requests",
                (("status", "submitted"),),
                "warn",
                only=f"/sales/requests/{rid}" if rid else None,
            ),
            Stat(
                "컨펌 대기",
                dn,
                "/sales/designs",
                (),
                "warn",
                only=f"/sales/designs/{did}" if did else None,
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


def _requests_tab(db: Session) -> list[Stat]:
    def build() -> list[Stat]:
        n = _by_status(db, DesignRequest.status)
        p = "/sales/requests"
        active = sum(n.get(s, 0) for s in sales_rules.REQUEST_ACTIVE)
        out = [Stat("진행 중", active, p)]
        out += [
            Stat(lb, n.get(s, 0), p, (("status", s),))
            for s, lb in sales_rules.REQUEST_STATUS.items()
            if s != "returned"
        ]
        out.append(Stat("전체", sum(n.values()), p, (("status", ""),)))
        out.append(
            Stat("보완 요청", n.get("returned", 0), p, (("status", "returned"),), "warn", "flag")
        )
        return out

    return cached("tab.requests", build)


def _designs_tab(db: Session) -> list[Stat]:
    def build() -> list[Stat]:
        n = _by_status(db, Design.status)
        p = "/sales/designs"
        out = [Stat("컨펌 대기", sum(n.get(s, 0) for s in sales_rules.DESIGN_OPEN), p)]
        out += [
            Stat(lb, n.get(s, 0), p, (("view", "all"), ("status", s)))
            for s, lb in sales_rules.DESIGN_STATUS.items()
            if s != "revision"
        ]
        out.append(Stat("전체", sum(n.values()), p, (("view", "all"),)))
        out.append(
            Stat(
                "수정 요청",
                n.get("revision", 0),
                p,
                (("view", "all"), ("status", "revision")),
                "warn",
                "flag",
            )
        )
        return out

    return cached("tab.designs", build)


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


# ------------------------------------------------------------ 등록표


@dataclass(frozen=True)
class TabSpec:
    perm: str | None
    defaults: dict[str, str]  # 목록 필터의 기본값 (지금 고른 지표 표시용)
    build: Callable[[Session], list[Stat]]


MENU_STATS: dict[str, tuple[str | None, Callable[[Session], list[Stat]]]] = {
    "견적·디자인·수주": (sales_perm.VIEW, _sales_menu),
}
TAB_STATS: dict[str, TabSpec] = {
    "/sales/quotes": TabSpec(sales_perm.VIEW, {"status": ""}, _quotes_tab),
    "/sales/requests": TabSpec(sales_perm.VIEW, {"status": "active"}, _requests_tab),
    "/sales/designs": TabSpec(sales_perm.VIEW, {"view": "open", "status": ""}, _designs_tab),
    "/sales/orders": TabSpec(sales_perm.VIEW, {"status": "", "flag": ""}, _orders_tab),
}


def has_menu(label: str) -> bool:
    return label in MENU_STATS


def has_tab(href: str) -> bool:
    return href in TAB_STATS


def menu_stats(db: Session, label: str, can: Callable[[str], bool]) -> list[Stat]:
    spec = MENU_STATS.get(label)
    if spec is None or (spec[0] and not can(spec[0])):
        return []
    return spec[1](db)


def tab_stats(
    db: Session, href: str, query: dict[str, str], can: Callable[[str], bool]
) -> list[Stat]:
    """지금 목록 필터(query)와 같은 지표에 active 표시."""
    spec = TAB_STATS.get(href)
    if spec is None or (spec.perm and not can(spec.perm)):
        return []
    current = {k: query.get(k, d) for k, d in spec.defaults.items()}
    out = []
    for st in spec.build(db):
        mine = {k: dict(st.params).get(k, d) for k, d in spec.defaults.items()}
        out.append(replace(st, active=mine == current))
    return out
