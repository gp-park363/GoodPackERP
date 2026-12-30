"""문서 조회 (12/21, 관리 › 문서 조회): 번호 하나로 상태·멈춘 이유·다음 할 사람·이력.

- KINDS: 찾을 수 있는 문서 종류. 번호·상대처·제품 이름으로 찾는다.
- needs(): 이 문서가 지금 왜 멈췄고 누가 무엇을 해야 하나. 저장하지 않고 지금 데이터로 계산한다.
  고객 발주·견적·의뢰는 진행 현황 칸을 그대로 쓰고, 발주·작업지시 등은 문서 상태를 직접 본다.
- 금액은 넣지 않는다. 필요하면 원래 문서를 연다.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, func, or_, select, tuple_
from sqlalchemy.orm import Session

from app.core import clock
from app.core.activity import STATUS_PREFIX, ActivityLog
from app.core.audit import AuditLog
from app.core.auth.models import AppUser, Role, RolePermission, UserRole
from app.core.auth.service import users_with_permission
from app.domain.costing import permissions as cost_perm
from app.domain.costing.models import SETTLEMENT_KIND_LABEL, SETTLEMENT_STATUS_LABEL, Settlement
from app.domain.masterdata import permissions as md_perm
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata.models import Customer, Item, Layout, LayoutLine, Partner
from app.domain.material import manual
from app.domain.material import permissions as mat_perm
from app.domain.material import rules as mat_rules
from app.domain.material.models import PurchaseOrder, PurchaseOrderLine, Requirement
from app.domain.mes import permissions as mes_perm
from app.domain.mes import rules as mes_rules
from app.domain.mes import service as mes
from app.domain.mes.models import OutsourceOrder
from app.domain.production import changes, planning
from app.domain.production import permissions as prod_perm
from app.domain.production import rules as prod_rules
from app.domain.production.models import ChangeRequest, Job, PrepTask, WorkOrder, WorkPlan
from app.domain.progress import service as pg
from app.domain.sales import permissions as sales_perm
from app.domain.sales import release
from app.domain.sales import rules as sales_rules
from app.domain.sales import service as sales_svc
from app.domain.sales.models import (
    Design,
    DesignRequest,
    DesignRequestItem,
    Quote,
    QuoteLine,
    SalesOrder,
    SalesOrderLine,
    SheetChange,
)
from app.domain.shipping import permissions as ship_perm
from app.domain.shipping.models import Shipment, ShipmentLine

SHIPMENT_STATUS = {"draft": "출하 지시", "confirmed": "출하 확정", "cancelled": "취소"}
SEARCH_LIMIT = 30  # 종류마다
MAX_ROWS = 5  # 한 문서가 걸린 고객 발주가 많을 때 (판 구성·합쳐 낸 발주)
HISTORY_LIMIT = 200


# ------------------------------------------------------------------ 문서 종류


@dataclass(frozen=True)
class Kind:
    label: str
    model: Any
    status: dict[str, str]
    url: Callable[[Any], str]  # 원래 화면
    perms: tuple[str, ...]  # 원래 화면을 여는 권한 (하나라도)
    party: Callable[[Session, Any], str]  # 상대처
    find: Callable[[Callable[[Any], ColumnElement[bool]]], list[ColumnElement[bool]]]
    done: tuple[str, ...] = ()  # 끝난 상태 (초록)
    off: tuple[str, ...] = ()  # 멈춘·취소 상태 (회색)


Like = Callable[[Any], ColumnElement[bool]]


def _items(like: Like) -> Any:
    return select(Item.id).where(or_(like(Item.name), like(Item.code)))


def _customer_ids(like: Like) -> Any:
    return select(Customer.id).where(like(Customer.name))


def _partner_ids(like: Like) -> Any:
    return select(Partner.id).where(like(Partner.name))


def _order_ids(like: Like) -> Any:
    """고객·제품 이름, 고객 발주서 번호로 찾은 고객 발주."""
    lines = select(SalesOrderLine.order_id).where(SalesOrderLine.item_id.in_(_items(like)))
    return select(SalesOrder.id).where(
        or_(
            SalesOrder.customer_id.in_(_customer_ids(like)),
            like(SalesOrder.customer_po),
            SalesOrder.id.in_(lines),
        )
    )


def _job_party(db: Session, job_id: int | None) -> str:
    job = db.get(Job, job_id) if job_id else None
    return job.order.customer.name if job else ""


def _wo_party(db: Session, wo: WorkOrder) -> str:
    names = [_job_party(db, wo.job_id), wo.partner.name if wo.partner else ""]
    return " · ".join(n for n in names if n)


def _prep_party(db: Session, t: PrepTask) -> str:
    names = [_job_party(db, t.job_id), t.partner.name if t.partner else ""]
    return " · ".join(n for n in names if n)


def _customer_name(db: Session, customer_id: int | None) -> str:
    c = db.get(Customer, customer_id) if customer_id else None
    return c.name if c else ""


def _find_layout(like: Like) -> list[ColumnElement[bool]]:
    lines = select(LayoutLine.layout_id).where(LayoutLine.item_id.in_(_items(like)))
    return [
        like(Layout.code),
        like(Layout.name),
        Layout.customer_id.in_(_customer_ids(like)),
        Layout.id.in_(lines),
    ]


KINDS: dict[str, Kind] = {
    "quote": Kind(
        "견적",
        Quote,
        sales_rules.QUOTE_STATUS,
        lambda q: f"/sales/quotes/{q.id}",
        (sales_perm.VIEW, sales_perm.DESIGN_VIEW),
        lambda _db, q: q.customer.name,
        lambda like: [
            like(Quote.code),
            Quote.customer_id.in_(_customer_ids(like)),
            Quote.id.in_(select(QuoteLine.quote_id).where(QuoteLine.item_id.in_(_items(like)))),
        ],
        done=("won",),
        off=("lost",),
    ),
    "design_request": Kind(
        "디자인·목형 의뢰",
        DesignRequest,
        sales_rules.REQUEST_STATUS,
        lambda r: f"/sales/requests/{r.id}",
        (sales_perm.DESIGN_VIEW,),
        lambda _db, r: r.customer.name,
        lambda like: [
            like(DesignRequest.code),
            DesignRequest.customer_id.in_(_customer_ids(like)),
            DesignRequest.id.in_(
                select(DesignRequestItem.request_id).where(
                    DesignRequestItem.item_id.in_(_items(like))
                )
            ),
        ],
        done=("confirmed",),
        off=("stopped",),
    ),
    "design": Kind(
        "디자인",
        Design,
        sales_rules.DESIGN_STATUS,
        lambda d: f"/sales/designs/{d.id}",
        (sales_perm.DESIGN_VIEW,),
        lambda db, d: _customer_name(db, d.item.customer_id),
        lambda like: [
            like(Design.code),
            Design.item_id.in_(_items(like)),
            Design.item_id.in_(select(Item.id).where(Item.customer_id.in_(_customer_ids(like)))),
        ],
        done=("fixed",),
        off=("stopped",),
    ),
    "layout": Kind(
        "판 구성",
        Layout,
        md_rules.LAYOUT_STATUS,
        lambda lay: f"/masterdata/layouts/{lay.id}",
        (md_perm.VIEW,),
        lambda db, lay: _customer_name(db, lay.customer_id),
        _find_layout,
        done=("confirmed",),
        off=("stopped",),
    ),
    "sales_order": Kind(
        "고객 발주",
        SalesOrder,
        sales_rules.ORDER_STATUS,
        lambda o: f"/sales/orders/{o.id}",
        (sales_perm.VIEW, sales_perm.DESIGN_VIEW),
        lambda _db, o: o.customer.name,
        lambda like: [like(SalesOrder.code), SalesOrder.id.in_(_order_ids(like))],
        done=("confirmed",),
        off=("cancelled",),
    ),
    "job": Kind(
        "Job",
        Job,
        prod_rules.JOB_STATUS,
        lambda j: f"/production/jobs/{j.id}",
        (prod_perm.JOB_VIEW,),
        lambda _db, j: j.order.customer.name,
        lambda like: [like(Job.code), Job.order_id.in_(_order_ids(like))],
        done=("split", "closed"),
        off=("cancelled",),
    ),
    # 작업지시·준비 작업은 이름으로 찾으면 너무 많이 나온다: 번호와 외주처·업체 이름만
    "work_order": Kind(
        "작업지시",
        WorkOrder,
        prod_rules.WO_STATUS,
        lambda w: f"/production/jobs/{w.job_id}",
        (prod_perm.JOB_VIEW,),
        _wo_party,
        lambda like: [like(WorkOrder.code), WorkOrder.partner_id.in_(_partner_ids(like))],
        done=("done",),
        off=("cancelled",),
    ),
    "prep_task": Kind(
        "준비 작업",
        PrepTask,
        prod_rules.PREP_STATUS,
        lambda t: f"/production/jobs/{t.job_id}" if t.job_id else "/design/dies",
        (prod_perm.JOB_VIEW,),
        _prep_party,
        lambda like: [like(PrepTask.code), PrepTask.partner_id.in_(_partner_ids(like))],
        done=("done", "skipped"),
    ),
    "purchase_order": Kind(
        "발주",
        PurchaseOrder,
        mat_rules.PO_STATUS,
        lambda po: f"/purchase/orders/{po.id}",
        (mat_perm.VIEW, mat_perm.SHEET_ORDER, mat_perm.SHEET_VIEW, mat_perm.SUB_VIEW),
        lambda _db, po: po.partner.name,
        lambda like: [
            like(PurchaseOrder.code),
            PurchaseOrder.partner_id.in_(_partner_ids(like)),
            PurchaseOrder.id.in_(
                select(PurchaseOrderLine.po_id).where(PurchaseOrderLine.item_id.in_(_items(like)))
            ),
        ],
        done=("closed",),
        off=("cancelled",),
    ),
    "outsource_order": Kind(
        "외주",
        OutsourceOrder,
        mes_rules.OS_STATUS,
        lambda x: f"/outsource/orders/{x.id}",
        (mes_perm.OS_VIEW,),
        lambda _db, x: x.partner.name,
        lambda like: [
            like(OutsourceOrder.code),
            OutsourceOrder.partner_id.in_(_partner_ids(like)),
            OutsourceOrder.work_order_id.in_(
                select(WorkOrder.id)
                .join(Job, Job.id == WorkOrder.job_id)
                .where(Job.order_id.in_(_order_ids(like)))
            ),
        ],
        done=("done",),
        off=("cancelled",),
    ),
    "shipment": Kind(
        "출하",
        Shipment,
        SHIPMENT_STATUS,
        lambda s: f"/shipping/shipments/{s.id}",
        (ship_perm.VIEW,),
        lambda _db, s: s.customer.name,
        lambda like: [
            like(Shipment.code),
            Shipment.order_id.in_(_order_ids(like)),
            Shipment.id.in_(
                select(ShipmentLine.shipment_id).where(ShipmentLine.item_id.in_(_items(like)))
            ),
        ],
        done=("confirmed",),
        off=("cancelled",),
    ),
    "settlement": Kind(
        "정산서",
        Settlement,
        SETTLEMENT_STATUS_LABEL,
        lambda s: f"/costing/settlements?month={s.month}",
        (cost_perm.SETTLE_VIEW, cost_perm.SETTLE, *cost_perm.SETTLE_KIND.values()),
        lambda _db, s: s.partner.name,
        lambda like: [Settlement.partner_id.in_(_partner_ids(like))],
        done=("confirmed",),
    ),
}


@dataclass
class Doc:
    entity: str
    obj: Any
    party: str

    @property
    def kind(self) -> Kind:
        return KINDS[self.entity]

    @property
    def key(self) -> str:
        return f"{self.entity}-{self.obj.id}"

    @property
    def code(self) -> str:
        if self.entity == "settlement":  # 번호가 없다: 월 · 종류
            return f"{self.obj.month} {SETTLEMENT_KIND_LABEL[self.obj.kind]}"
        return self.obj.code

    @property
    def status(self) -> str:
        return str(self.kind.status.get(self.obj.status, self.obj.status))

    @property
    def tone(self) -> str:
        s, k = self.obj.status, self.kind
        if s in k.done:
            return "green"
        if s in k.off:
            return "grey"
        if s in ("returned", "revision", "adjust", "rejected", "hold", "remake"):
            return "orange"
        return "blue"

    @property
    def url(self) -> str:
        return self.kind.url(self.obj)

    @property
    def admin_url(self) -> str:
        return f"/admin/docs/{self.key}"

    @property
    def note(self) -> str:
        """작업지시는 번호만으로 알기 어려워 공정 이름을 붙인다."""
        if self.entity == "work_order":
            return self.obj.process.name or ""
        if self.entity == "prep_task":
            return str(sales_rules.PREP_TASKS.get(self.obj.task_code, self.obj.task_code))
        return ""


def doc_of(db: Session, entity: str, obj: Any) -> Doc:
    return Doc(entity, obj, KINDS[entity].party(db, obj))


def get(db: Session, key: str) -> Doc | None:
    """key = 종류-id (purchase_order-12)."""
    entity, _, num = key.partition("-")
    if entity not in KINDS or not num.isdigit() or len(num) > 18:
        return None
    obj = db.get(KINDS[entity].model, int(num))
    return doc_of(db, entity, obj) if obj is not None else None


# ------------------------------------------------------------------ 찾기


@dataclass
class Found:
    docs: list[Doc]
    exact: Doc | None = None  # 번호가 정확히 맞는 문서가 하나
    more: bool = False  # 종류별 한도를 넘어 다 못 보여 줌


def search(db: Session, q: str, entity: str = "") -> Found:
    """번호·이름의 일부로 찾는다. 번호가 앞에서 맞는 것부터, 그 안에서 최근 변경 순."""
    q = q.strip()
    if not q:
        return Found([])
    low = q.lower()

    def like(col: Any) -> ColumnElement[bool]:
        return col.icontains(q, autoescape=True)

    docs: list[Doc] = []
    exact: list[Doc] = []
    more = False
    for ent, k in KINDS.items():
        if entity and ent != entity:
            continue
        m = k.model
        if ent != "settlement":
            hit = db.scalars(select(m).where(func.lower(m.code) == low)).unique().all()
            exact += [doc_of(db, ent, x) for x in hit]
        rows = list(
            db.scalars(
                select(m)
                .where(or_(*k.find(like)))
                .order_by(m.updated_at.desc(), m.id.desc())
                .limit(SEARCH_LIMIT + 1)
            ).unique()
        )
        more = more or len(rows) > SEARCH_LIMIT
        docs += [doc_of(db, ent, x) for x in rows[:SEARCH_LIMIT]]
    keys = {d.key for d in docs}
    docs += [d for d in exact if d.key not in keys]
    docs.sort(key=lambda d: d.obj.updated_at, reverse=True)
    docs.sort(key=lambda d: not d.code.lower().startswith(low))
    return Found(docs, exact[0] if len(exact) == 1 else None, more)


# ------------------------------------------------------------------ 이어진 진행 건 (고객
# 발주·견적·의뢰)


def _distinct(ids: Iterable[int | None]) -> list[int]:
    return sorted({i for i in ids if i}, reverse=True)


def _quote_key(db: Session, d: Design) -> list[tuple[str, int]]:
    q = sales_svc.quote_of_design(db, d)
    if q is not None:
        return [("quote", q.id)]
    ri = db.get(DesignRequestItem, d.request_item_id) if d.request_item_id else None
    return [("request", ri.request_id)] if ri else []


def _request_key(db: Session, request_id: int | None) -> list[tuple[str, int]]:
    r = db.get(DesignRequest, request_id) if request_id else None
    if r is None:
        return []
    return [("quote", r.quote_id)] if r.quote_id else [("request", r.id)]


def _orders_with(db: Session, cond: ColumnElement[bool]) -> list[int]:
    return _distinct(db.scalars(select(SalesOrderLine.order_id).where(cond)))


def _po_orders(db: Session, po: PurchaseOrder) -> list[int]:
    line_ids = [ln.id for ln in po.lines]
    job_ids = [ln.job_id for ln in po.lines if ln.job_id]
    order_lines = [ln.order_line_id for ln in po.lines if ln.order_line_id]
    ids: list[int | None] = [ln.preorder_order_id for ln in po.lines]
    ids += db.scalars(select(Job.order_id).where(Job.id.in_(job_ids)))
    ids += _orders_with(db, SalesOrderLine.id.in_(order_lines))
    ids += db.scalars(select(Requirement.order_id).where(Requirement.po_line_id.in_(line_ids)))
    return _distinct(ids)


def _row_keys(db: Session, doc: Doc) -> list[tuple[str, int]]:
    x = doc.obj
    match doc.entity:
        case "quote":
            return [("quote", x.id)]
        case "design_request":
            return _request_key(db, x.id)
        case "design":
            orders = _orders_with(db, SalesOrderLine.design_id == x.id)
            return [("order", i) for i in orders] or _quote_key(db, x)
        case "layout":
            orders = _orders_with(db, SalesOrderLine.layout_id == x.id)
            if orders:
                return [("order", i) for i in orders]
            return [("quote", x.quote_id)] if x.quote_id else _request_key(db, x.request_id)
        case "sales_order":
            return [("order", x.id)]
        case "job" | "shipment":
            return [("order", x.order_id)]
        case "work_order":
            return [("order", mes.job_of(db, x).order_id)]
        case "prep_task":
            job = db.get(Job, x.job_id) if x.job_id else None
            return [("order", job.order_id)] if job else _request_key(db, x.request_id)
        case "purchase_order":
            return [("order", i) for i in _po_orders(db, x)]
        case "outsource_order":
            return [("order", mes.job_of(db, mes.os_wo(db, x)).order_id)]
    return []


def rows_of(db: Session, doc: Doc) -> tuple[list[pg.Row], int]:
    """이 문서가 걸린 진행 건 (최근 MAX_ROWS건)과 전체 건수."""
    keys = _row_keys(db, doc)
    rows = [r for k, i in keys[:MAX_ROWS] if (r := pg.get_row(db, k, i)) is not None]
    return rows, len(keys)


def related(db: Session, doc: Doc, rows: list[pg.Row]) -> list[Doc]:
    """이어진 문서와 그 상태 (흐름 순서). 준비 작업·작업지시는 Job 바로 뒤에."""
    out: dict[str, Doc] = {}

    def add(entity: str, obj: Any) -> None:
        if obj is not None and f"{entity}-{obj.id}" not in out:
            d = doc_of(db, entity, obj)
            out[d.key] = d

    for row in rows:
        layouts: list[Layout] = []
        if row.kind == "order":
            layouts = [ln.layout for ln in row.obj.lines if ln.layout is not None]
        elif row.kind == "request":
            layouts = pg.layouts_of(db, [row.obj.id])
        for d in pg.related_docs(db, row):
            if d.entity == "sales_order":  # 판 구성은 디자인과 고객 발주 사이
                for lay in layouts:
                    add("layout", lay)
            obj = db.get(KINDS[d.entity].model, d.id)
            add(d.entity, obj)
            if d.entity == "job" and isinstance(obj, Job):
                for t in obj.prep_tasks:
                    add("prep_task", t)
                for w in obj.work_orders:
                    add("work_order", w)
        for lay in layouts:
            add("layout", lay)
    out.pop(doc.key, None)
    return list(out.values())


# ------------------------------------------------------------------ 왜 멈췄나 · 다음 할 일


@dataclass
class Need:
    why: str  # 지금 상황 (멈춘 이유)
    todo: str = ""  # 할 일
    dept: str = ""  # 맡은 곳 (부서·협력사)
    people: list[str] = field(default_factory=list)
    url: str | None = None
    bad: bool = False  # 막힘·기한 지남


def _names(db: Session, ids: Iterable[int | None]) -> list[str]:
    want = [i for i in dict.fromkeys(ids) if i]
    if not want:
        return []
    users = db.scalars(
        select(AppUser)
        .where(AppUser.id.in_(want), AppUser.is_active.is_(True))
        .order_by(AppUser.name)
    ).unique()
    return [u.name for u in users]


def _holders(db: Session, *perms: str) -> list[str]:
    """그 일을 하는 사람 (시스템 관리자처럼 전체 권한만 가진 사람은 뺀다)."""
    return _names(db, [u for p in perms for u in users_with_permission(db, p, explicit=True)])


def _day(d: Any) -> str:
    return f"{d:%m/%d}" if d else ""


def _codes(lines: list[PurchaseOrderLine]) -> str:
    names = [ln.item.name or ln.item.code for ln in lines]
    return names[0] + (f" 외 {len(names) - 1}건" if len(names) > 1 else "")


def _po_needs(db: Session, po: PurchaseOrder) -> list[Need]:
    url = f"/purchase/orders/{po.id}"
    sheet = "sheet" in manual.groups_of(po)
    sub = "sub" in manual.groups_of(po)
    direct = any(ln.order_line_id for ln in po.lines)  # 구매 완제품은 영업이 발주
    buyer = "영업" if sheet or (direct and not sub) else "관리(구매)"
    if sheet:
        buyers = _holders(db, mat_perm.SHEET_ORDER)
    elif direct and not sub:
        buyers = _holders(db, sales_perm.ORDER_PURCHASE)
    else:
        buyers = _holders(db, mat_perm.SUB_ORDER, mat_perm.ORDER_EDIT)
    if po.status == "draft":
        return [Need("아직 발주하지 않은 발주서", "발주서를 확인하고 발주", buyer, buyers, url)]
    if po.status != "sent":
        return []
    out: list[Need] = []
    by: dict[str, list[PurchaseOrderLine]] = {}
    for ln in po.lines:
        by.setdefault("wait" if ln.status in mat_rules.WAITING_REPLY else ln.status, []).append(ln)
    if lines := by.get("wait"):
        late = bool(po.reply_due_at and po.reply_due_at < clock.now())
        due = f", 기한 {clock.to_local(po.reply_due_at):%m/%d %H:%M}" if po.reply_due_at else ""
        seen = "발주서를 열어 봄" if po.viewed_at else "발주서를 아직 안 열어 봄"
        out.append(
            Need(
                f"공급사 회신 대기: {_codes(lines)} ({seen}{due}{' 지남' if late else ''})",
                f"공급사는 포털에서 회신. 늦으면 {buyer} 담당이 전화로 받아 대리 입력",
                f"{po.partner.name} · {buyer}",
                buyers,
                url,
                late,
            )
        )
    for ln in by.get("adjust", []):
        want = [f"{ln.adjust_qty:,.0f}" if ln.adjust_qty else "", _day(ln.adjust_date)]
        text = " ".join(w for w in want if w)
        why = f"공급사 조정 요청: {ln.item.name}" + (f" → {text}" if text else "")
        group = manual.group_of(ln.item)
        people = _holders(db, mat_perm.ADJUST_PERMS[group]) if group else buyers
        out.append(
            Need(
                why + (f" ({ln.adjust_reason})" if ln.adjust_reason else ""),
                "조정을 승인하거나 공급사와 다시 정하기",
                buyer,
                people,
                url,
                True,
            )
        )
    if lines := by.get("rejected"):
        out.append(
            Need(
                f"공급사 거절: {_codes(lines)}", "다른 공급사로 다시 발주", buyer, buyers, url, True
            )
        )
    coming = [ln for s in ("confirmed", "shipped", "partial") for ln in by.get(s, [])]
    if coming:
        dates = [
            d.confirmed_date
            for ln in coming
            for d in ln.deliveries
            if d.status in ("confirmed", "shipped")
        ]
        first = min(dates, default=None)
        late = bool(first and first < clock.today())
        when = f" ({_day(first)} 예정{', 지남' if late else ''})" if first else ""
        if po.deliver_partner is not None:
            who, people = po.deliver_partner.name, []
            todo = "외주처가 포털에서 수령 확인"
        else:
            who = "입고 담당"
            people = _holders(db, mat_perm.SHEET_RECEIVE if sheet else mat_perm.SUB_RECEIVE)
            todo = "들어오면 입고 처리"
        if late:
            todo += ". 늦어지면 공급사에 새 날짜를 받아 일정 변경"
        out.append(Need(f"입고 전: {_codes(coming)}{when}", todo, who, people, url, late))
    return out


def _os_needs(db: Session, x: OutsourceOrder) -> list[Need]:
    url = f"/outsource/orders/{x.id}"
    editors = _holders(db, mes_perm.OS_ORDER)  # 외주 발주 = 영업 (12/24)
    partner = x.partner.name
    if x.status == "draft":
        gate = planning.design_gate(mes.job_of(db, mes.os_wo(db, x)))
        return [
            Need(
                f"아직 발주하지 않은 외주{f' ({gate})' if gate else ''}",
                "외주 발주 보내기",
                "영업",
                editors,
                url,
                bool(gate),
            )
        ]
    if x.status in ("adjust", "rejected"):
        what = "조정 요청" if x.status == "adjust" else "거절"
        return [
            Need(
                f"외주처 {what}" + (f": {x.reply_reason}" if x.reply_reason else ""),
                "외주처와 다시 정하기 (업체를 바꾸려면 생산관리가 외주 변경)",
                "영업",
                editors,
                url,
                True,
            )
        ]
    if x.status == "sent":
        seen = "열어 봄" if x.viewed_at else "아직 안 열어 봄"
        req = f", 요청 완료일 {_day(x.required_date)}" if x.required_date else ""
        return [
            Need(
                f"외주처 회신 대기 ({seen}{req})",
                "외주처가 포털에서 수락·일정 회신. 전화로 받았으면 대리 입력",
                f"{partner} · 생산관리",
                _holders(db, mes_perm.OS_EDIT),
                url,
            )
        ]
    if x.status != "accepted":
        return []
    late = bool(x.finish_plan and x.finish_plan < clock.today())
    plan = f" ({_day(x.finish_plan)} 완료 예정{', 지남' if late else ''})" if x.finish_plan else ""
    match mes.os_stage(db, x):
        case "receive":
            return [Need("외주처 수령 확인 전", "포털에서 수령 확인", partner, [], url)]
        case "work":
            return [
                Need(f"외주처 작업 중{plan}", "포털에서 작업 실적 입력", partner, [], url, late)
            ]
        case "ship":
            return [Need("외주 작업 끝, 출고 전", "포털에서 출고 처리", partner, [], url)]
        case "wait":
            wo = mes.os_wo(db, x)
            prev = _prev_wo(db, wo)
            if prev is not None:
                return [
                    Need(
                        f"앞 공정 {prev.process.name} {prod_rules.WO_STATUS[prev.status]}",
                        "앞 공정이 끝나야 외주처로 보낼 수 있음",
                        prev.partner.name if prev.partner else "생산",
                        [],
                        f"/production/jobs/{prev.job_id}",
                    )
                ]
            return [
                Need(
                    "외주처로 보내기 전",
                    "사급 출고 처리",
                    "생산관리",
                    _holders(db, mes_perm.OS_EDIT),
                    url,
                )
            ]
    return []


def _prev_wo(db: Session, wo: WorkOrder) -> WorkOrder | None:
    """아직 안 끝난 앞 공정."""
    return next(
        (
            w
            for w in mes.chain(db, wo)
            if w.routing_seq < wo.routing_seq and w.status not in ("done", "cancelled")
        ),
        None,
    )


# 착수 조건 글 시작 → (맡은 곳, 권한). 글이 바뀌면 여기도 맞춘다 (planning.start_conditions)
CONDITION_OWNER: list[tuple[str, str, tuple[str, ...]]] = [
    ("Job 보류", "생산관리", (prod_perm.PLAN_EDIT,)),
    ("디자인 컨펌", "디자인실", (sales_perm.DESIGN_EDIT,)),
    ("인쇄 작업계획", "생산관리", (prod_perm.PLAN_EDIT,)),
    ("소부", "출력실", (prod_perm.PLATE_EDIT,)),
    ("시트 자재", "입고 담당", (mat_perm.SHEET_RECEIVE,)),
    ("수지판", "영업·디자인", (prod_perm.RESIN_ORDER,)),
    ("박·형압판", "영업·디자인", (prod_perm.FOIL_ORDER,)),
    ("목형", "목형실", (prod_perm.DIE_ORDER,)),
    ("모 Job", "생산", ()),
]


def _wo_needs(db: Session, wo: WorkOrder) -> list[Need]:
    if wo.status in ("done", "cancelled"):
        return []
    url = f"/production/jobs/{wo.job_id}"
    name = wo.process.name
    out: list[Need] = []
    prev = _prev_wo(db, wo)
    # 바로 앞이 소부면 착수 조건 '소부 미완료'와 같은 말이라 하나만
    if prev is not None and not (
        wo.process_code == planning.PRINT and prev.process_code == planning.PLATE
    ):
        out.append(
            Need(
                f"앞 공정 {prev.process.name} {prod_rules.WO_STATUS[prev.status]} ({prev.code})",
                f"{prev.process.name} 실적이 먼저",
                prev.partner.name if prev.partner else "생산",
                [],
                url,
            )
        )
    for why in planning.start_conditions(db, wo):
        owner = next((o for o in CONDITION_OWNER if why.startswith(o[0])), None)
        dept, perms = (owner[1], owner[2]) if owner else ("생산관리", (prod_perm.PLAN_EDIT,))
        out.append(Need(why, "이 조건이 풀려야 작업 시작", dept, _holders(db, *perms), url, True))
    if wo.is_outsourced:
        x = mes.os_of(db, wo)
        if x is not None:
            return out + [n for n in _os_needs(db, x) if n.why not in {o.why for o in out}]
        return out or [
            Need(f"{name} 외주 발주가 없음", "외주 발주", "영업", _holders(db, mes_perm.OS_ORDER))
        ]
    if wo.process_code == planning.PLATE:
        if not out or wo.status in ("working", "remake"):
            out.append(
                Need(
                    f"{name} {prod_rules.PLATE_STATUS[wo.status]}",
                    "소부 완료 처리",
                    "출력실",
                    _holders(db, prod_perm.PLATE_EDIT),
                    "/production/plates",
                )
            )
        return out
    if wo.status in ("working", "remake"):
        out.append(_floor_need(db, wo, f"{name} {prod_rules.WO_STATUS[wo.status]}"))
        return out
    plan = db.scalar(select(WorkPlan).where(WorkPlan.work_order_id == wo.id))
    if plan is None or plan.status == "planned":
        state = "편성 전" if plan is None else "작성, 확정 전"
        out.append(
            Need(
                f"작업계획 {state}",
                "작업계획에 편성" if plan is None else "작업계획 확정",
                "생산관리",
                _holders(db, prod_perm.PLAN_EDIT),
                "/production/plan",
            )
        )
    elif not out:
        slot = planning.slot_label(plan.plan_date, plan.shift)
        late = (plan.plan_date, plan.shift) < planning.slots()[0]
        why = f"{slot} 계획{' (지남)' if late else ''}, 실적 전"
        out.append(_floor_need(db, wo, why, bad=late))
    return out


def _floor_need(db: Session, wo: WorkOrder, why: str, *, bad: bool = False) -> Need:
    leads = _names(db, planning.leads_of(db, wo.process_code))
    return Need(why, f"{wo.process.name} 실적 입력", "생산현장", leads, f"/mes/wo/{wo.id}", bad)


def _job_needs(db: Session, job: Job) -> list[Need]:
    if job.status in ("split", "closed", "cancelled"):
        return []
    url = f"/production/jobs/{job.id}"
    planners = _holders(db, prod_perm.PLAN_EDIT)
    if job.status == "hold":
        why = "Job 보류" + (f": {job.hold_reason}" if job.hold_reason else "")
        return [Need(why, "보류 이유를 풀고 해제", "생산관리", planners, url, True)]
    if job.status == "review":
        return [Need("분할 납품 확인 대기", "분할 방법을 정하고 시작", "생산관리", planners, url)]
    live = [w for w in job.work_orders if w.status not in ("done", "cancelled")]
    now = next((w for w in live if w.status in ("working", "remake")), None) or next(
        iter(live), None
    )
    if now is None:
        return []
    out = _wo_needs(db, now)
    for n in out:
        n.why = f"{now.process.name}: {n.why}"
    return out


def _design_needs(db: Session, d: Design) -> list[Need]:
    url = f"/sales/designs/{d.id}"
    who = _names(db, [d.designer_id]) or _holders(db, sales_perm.DESIGN_EDIT)
    match d.status:
        case "received" | "working":
            why = "시안 만드는 중" if d.status == "working" else "디자인 작업 시작 전"
            return [Need(why, "시안을 만들어 발송", "디자인실", who, url)]
        case "revision":
            return [Need("고객 수정 요청", "수정 시안을 다시 발송", "디자인실", who, url)]
        case "sent":
            q = sales_svc.quote_of_design(db, d)
            rep = _names(db, [q.created_by if q else None]) or _holders(db, sales_perm.QUOTE_EDIT)
            return [Need("시안 발송, 고객 컨펌 대기", "고객 컨펌을 받아 기록", "영업", rep, url)]
        case "confirmed":
            return [Need("고객 컨펌 완료, 확정 전", "디자인 확정", "디자인실", who, url)]
    return []


def _layout_needs(db: Session, lay: Layout) -> list[Need]:
    url = f"/masterdata/layouts/{lay.id}"
    out = [
        Need(
            f"원지·원단 발주 변경 처리 중: {c.proposal}",
            "발주를 바꾸고 처리 완료",
            "영업",
            _holders(db, mat_perm.SHEET_ORDER),
            url,
            True,
        )
        for c in db.scalars(
            select(SheetChange).where(SheetChange.layout_id == lay.id, SheetChange.status == "open")
        )
    ]
    if lay.status == "draft":
        die = _holders(db, md_perm.LAYOUT_EDIT)
        out.append(Need("판 구성 확정 전", "판 구성을 확인하고 확정", "목형실", die, url))
    return out


def _prep_needs(db: Session, t: PrepTask) -> list[Need]:
    if t.status in ("done", "skipped"):
        return []
    dept = "목형실" if t.task_code == "PP03" else "영업·디자인"
    who = _names(db, [t.assignee_id]) or _holders(
        db, prod_perm.PREP_PERMS.get(t.task_code, prod_perm.PREP_EDIT)
    )
    url = KINDS["prep_task"].url(t)
    if t.ordered_at is None:
        return [Need("업체 발주 전", "제작 업체에 발주", dept, who, url)]
    late = bool(t.due_date and t.due_date < clock.today())
    when = f" ({_day(t.due_date)} 예정{', 지남' if late else ''})" if t.due_date else ""
    name = t.partner.name if t.partner else "업체"
    return [Need(f"{name} 제작 중, 입고 전{when}", "들어오면 입고 처리", dept, who, url, late)]


def _shipment_needs(db: Session, s: Shipment) -> list[Need]:
    if s.status != "draft":
        return []
    url = f"/shipping/shipments/{s.id}"
    late = s.ship_date < clock.today()
    when = f"출하일 {_day(s.ship_date)}{', 지남' if late else ''}"
    if s.direct_partner is not None:
        todo = "포털에서 인수 증빙을 올리면 확정"
        return [Need(f"고객 직납 중 ({when})", todo, s.direct_partner.name, [], url, late)]
    who = _holders(db, ship_perm.EDIT)
    return [Need(f"출하 확정 전 ({when})", "적재하고 출하 확정", "출하", who, url, late)]


def _settlement_needs(db: Session, s: Settlement) -> list[Need]:
    if s.status != "draft":
        return []
    dept = "관리" if s.kind == "sub" else "영업"
    who = _holders(db, cost_perm.SETTLE_KIND[s.kind], cost_perm.SETTLE)
    return [Need("정산서 확정 전", "내용을 확인하고 확정", dept, who, KINDS["settlement"].url(s))]


def _row_needs(db: Session, row: pg.Row) -> list[Need]:
    """진행 현황의 지금 차례를 그대로. 생산 확정 대기는 라인별 이유를 덧붙인다."""
    out: list[Need] = []
    for c in row.now:
        if c.dept_key == "sales" and row.owner is not None:
            who = _names(db, [row.owner.id])
        else:
            who = _names(db, pg.recipients(db, [f"dept:{c.dept_key}"]))
        text = f"{c.label}: {c.text}" + (
            f" (기한 {_day(c.deadline)} 지남)" if c.late == "late" else ""
        )
        out.append(Need(text, c.todo, c.dept, who, c.url, c.state == "blocked" or c.late == "late"))
    return out


def release_waiting(o: SalesOrder) -> list[str]:
    """생산 확정까지 안 풀린 조건 (라인별)."""
    if o.status != "confirmed":
        return []
    return [r for unit in release.units(o) for r in release.waiting_reasons(o, unit)]


def _change_needs(db: Session, doc: Doc, rows: list[pg.Row]) -> list[Need]:
    """이 고객 발주에 걸린 승인 대기 변경 요청."""
    ids = [r.obj.id for r in rows if r.kind == "order"]
    if not ids or doc.entity not in ("sales_order", "job", "work_order", "outsource_order"):
        return []
    return [
        Need(
            f"변경 승인 대기: {cr.summary}",
            "변경 요청을 승인하거나 반려",
            "영업" if changes.side_of(cr) == "sales" else "생산리더",
            _names(db, changes.deciders(db, cr)),
            f"/{changes.side_of(cr)}/changes",
            True,
        )
        for cr in db.scalars(
            select(ChangeRequest)
            .where(ChangeRequest.order_id.in_(ids), ChangeRequest.status == "pending")
            .order_by(ChangeRequest.id)
        ).unique()
    ]


_NEEDS: dict[str, Callable[[Session, Any], list[Need]]] = {
    "design": _design_needs,
    "layout": _layout_needs,
    "job": _job_needs,
    "work_order": _wo_needs,
    "prep_task": _prep_needs,
    "purchase_order": _po_needs,
    "outsource_order": _os_needs,
    "shipment": _shipment_needs,
    "settlement": _settlement_needs,
}


def needs(db: Session, doc: Doc, rows: list[pg.Row]) -> list[Need]:
    """이 문서가 멈춘 이유와 다음 할 일. 빈 목록이면 이 문서에서 할 일은 없다."""
    if doc.entity in _NEEDS:
        out = _NEEDS[doc.entity](db, doc.obj)
    elif doc.obj.status in doc.kind.off:  # 취소·실주·중지
        out = []
    else:
        out = [n for row in rows for n in _row_needs(db, row)]
    return out + _change_needs(db, doc, rows)


# ------------------------------------------------------------------ 이력


def _own_keys(doc: Doc) -> list[tuple[str, int]]:
    """이 문서의 이력에 함께 볼 것: 자기 자신과 딸린 줄."""
    keys = [(doc.entity, doc.obj.id)]
    if doc.entity == "sales_order":
        keys += [("sales_order_line", ln.id) for ln in doc.obj.lines]
    elif doc.entity == "job":
        keys += [("work_order", w.id) for w in doc.obj.work_orders]
        keys += [("prep_task", t.id) for t in doc.obj.prep_tasks]
    return keys


@dataclass
class Event:
    at: datetime
    who: str
    part: str  # 딸린 줄 이름 (고객 발주 라인 품목, 작업지시 공정)
    log: ActivityLog | None = None
    audit: AuditLog | None = None


def _part_names(doc: Doc) -> dict[tuple[str, int], str]:
    out: dict[tuple[str, int], str] = {}
    if doc.entity == "sales_order":
        out = {("sales_order_line", ln.id): ln.item.name or "" for ln in doc.obj.lines}
    elif doc.entity == "job":
        out = {("work_order", w.id): w.process.name or "" for w in doc.obj.work_orders}
        out |= {
            ("prep_task", t.id): str(sales_rules.PREP_TASKS.get(t.task_code, t.task_code))
            for t in doc.obj.prep_tasks
        }
    return out


def actor_names(
    db: Session, user_ids: Iterable[int | None], partner_ids: Iterable[int | None]
) -> tuple[dict[int, str], dict[int, str]]:
    users = {i for i in user_ids if i}
    partners = {i for i in partner_ids if i}
    return (
        {
            i: name
            for i, name in db.execute(select(AppUser.id, AppUser.name).where(AppUser.id.in_(users)))
        },
        {
            i: name
            for i, name in db.execute(
                select(Partner.id, Partner.name).where(Partner.id.in_(partners))
            )
        },
    )


ADMIN_MARK = " (관리자 처리)"


def admin_ids(db: Session) -> set[int]:
    """전체 권한(*)을 가진 시스템 관리자. 이들이 한 일은 「관리자 처리」로 보인다 (3장 11번)."""
    return set(
        db.scalars(
            select(UserRole.user_id)
            .join(RolePermission, RolePermission.role_code == UserRole.role_code)
            .join(Role, Role.code == UserRole.role_code)
            .where(RolePermission.permission == "*", Role.is_active.is_(True))
        )
    )


def history(db: Session, doc: Doc) -> list[Event]:
    """진행 기록과 감사 기록을 최근 것부터 합친다."""
    keys, parts = _own_keys(doc), _part_names(doc)
    logs = list(
        db.scalars(
            select(ActivityLog)
            .where(tuple_(ActivityLog.entity, ActivityLog.entity_id).in_(keys))
            .order_by(ActivityLog.id.desc())
            .limit(HISTORY_LIMIT)
        ).unique()
    )
    audits = list(
        db.scalars(
            select(AuditLog)
            .where(tuple_(AuditLog.entity, AuditLog.entity_id).in_(keys))
            .order_by(AuditLog.id.desc())
            .limit(HISTORY_LIMIT)
        )
    )
    users, partners = actor_names(
        db, (a.actor_user_id for a in audits), (a.actor_partner_id for a in audits)
    )
    admins = admin_ids(db)
    events = [
        Event(
            lg.created_at,
            (lg.author.name + (ADMIN_MARK if lg.author.id in admins else ""))
            if lg.author
            else "시스템",
            parts.get((lg.entity, lg.entity_id), ""),
            log=lg,
        )
        for lg in logs
    ]
    for a in audits:
        who = users.get(a.actor_user_id or 0, "시스템")
        if a.actor_user_id in admins:
            who += ADMIN_MARK
        if a.actor_partner_id in partners:
            who = f"{who} ({partners[a.actor_partner_id]})"
        events.append(
            Event(a.occurred_at, who, parts.get((a.entity, a.entity_id or 0), ""), audit=a)
        )
    events.sort(key=lambda e: e.at, reverse=True)
    return events[:HISTORY_LIMIT]


# 디자인은 진행 기록에 '상태:' 대신 동작 이름으로 남아 (12/15) 감사 기록의 동작으로 찾는다
DESIGN_ACTION = {
    "working": "start",
    "sent": "send_proof",
    "revision": "revision",
    "confirmed": "confirm",
    "fixed": "fix",
    "stopped": "stop",
}


@dataclass
class Since:
    at: datetime
    who: str
    exact: bool  # False = 상태를 바꾼 기록이 없어 마지막 변경 시각을 보인다


def since(db: Session, doc: Doc) -> Since:
    """지금 상태가 된 때와 바꾼 사람."""
    x = doc.obj
    if doc.entity == "design":
        a = db.scalar(
            select(AuditLog)
            .where(
                AuditLog.entity == "design",
                AuditLog.entity_id == x.id,
                AuditLog.action == DESIGN_ACTION.get(x.status),
            )
            .order_by(AuditLog.id.desc())
            .limit(1)
        )
        if a is not None:
            return Since(a.occurred_at, "".join(_names(db, [a.actor_user_id])) or "시스템", True)
    else:
        lg = db.scalar(
            select(ActivityLog)
            .where(
                ActivityLog.entity == doc.entity,
                ActivityLog.entity_id == x.id,
                ActivityLog.kind == "status",
                ActivityLog.content.startswith(STATUS_PREFIX, autoescape=True),
            )
            .order_by(ActivityLog.id.desc())
            .limit(1)
        )
        if lg is not None and lg.content.endswith(f"→ {doc.status}"):
            return Since(lg.created_at, lg.author.name if lg.author else "시스템", True)
    first = next(iter(doc.kind.status))
    if x.status == first:  # 처음 상태 그대로
        return Since(x.created_at, "".join(_names(db, [x.created_by])) or "시스템", True)
    return Since(x.updated_at, "".join(_names(db, [x.updated_by])) or "시스템", False)


# ------------------------------------------------------------------ 답변 남기기


def note_target(db: Session, doc: Doc) -> Any | None:
    """여기서 쓴 기록이 남는 문서: 담당자가 보는 화면이 있는 문서. 없으면 None."""
    match doc.entity:
        case "work_order":
            return mes.job_of(db, doc.obj)
        case "prep_task":
            if doc.obj.job_id:
                return db.get(Job, doc.obj.job_id)
            return db.get(DesignRequest, doc.obj.request_id) if doc.obj.request_id else None
        case "layout" | "settlement":
            return None
    return doc.obj
