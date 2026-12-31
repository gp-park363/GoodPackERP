"""문서 되돌리기 (관리자 처리, 12/24 묶음 5).

기준: plan/old/관리자·시스템 운영·BI 검토와 개발 일정.md 4.5.

상태 값을 직접 고르는 기능은 두지 않고, 문서 종류마다 정해 둔 되돌리기만 한다.
공통 규칙:
1. 뒤 단계가 이미 진행됐으면 막고 이유를 보여 준다 (뒤에서 앞으로 한 단계씩).
2. 누르기 전에 바뀌는 것을 목록으로 보여 준다.
3. 사유와 요청한 사람은 꼭 받는다.
4. 진행 기록과 감사 기록에 「관리자 처리」로 남긴다.
5. 문서 담당자·영향받는 부서·요청한 사람에게 알린다 (협력사가 본 문서면 협력사에도).
6. 월 마감이 잠긴 달은 막는다.

1순위는 재고·원가를 건드리지 않는다. 나간 품목 코드·확정한 품목 사양은 그대로 둔다.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import activity, audit, notify
from app.core.activity import STATUS_PREFIX, ActivityLog
from app.core.auth.models import AppUser
from app.core.auth.service import users_with_permission
from app.core.context import current_actor
from app.core.errors import BusinessError
from app.domain.costing import permissions as cost_perm
from app.domain.costing.models import MonthClose, Settlement
from app.domain.masterdata import permissions as md_perm
from app.domain.masterdata.models import Layout
from app.domain.material.models import PurchaseOrderLine, Requirement
from app.domain.mes import service as mes
from app.domain.mes.models import WorkResult
from app.domain.production import die, planning
from app.domain.production import permissions as prod_perm
from app.domain.production.models import Job, WorkOrder
from app.domain.progress import docs
from app.domain.sales import request as req_svc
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
from app.domain.shipping.models import Shipment

LABEL = "관리자 처리"


@dataclass(frozen=True)
class Action:
    key: str
    entity: str
    label: str  # 버튼 이름: 「확정 취소」
    applies: Callable[[Any], bool]  # 지금 상태에서 보이는 동작인가
    target: Callable[[Session, Any], str]  # 되돌린 뒤 상태 (값)
    blockers: Callable[[Session, Any], list[str]]  # 못 하는 이유
    effects: Callable[[Session, Any], list[str]]  # 함께 바뀌는 것 (상태 말고)
    do: Callable[[Session, Any, str], None]  # (db, 문서, 사유)
    people: Callable[[Session, Any], list[int]]  # 알릴 사람 (처리 전에 구한다)
    partner: Callable[[Any], int | None] = lambda _o: None  # 알릴 협력사


def _ids(*xs: int | None) -> list[int]:
    return [x for x in dict.fromkeys(xs) if x]


def _holders(db: Session, *perms: str) -> list[int]:
    return [u for p in perms for u in users_with_permission(db, p, explicit=True)]


def _status_name(entity: str, value: str) -> str:
    return str(docs.KINDS[entity].status.get(value, value))


# ================================================================ 견적: 발주서 → 제출


def _quote_orders(db: Session, q: Quote) -> list[SalesOrder]:
    return list(db.scalars(select(SalesOrder).where(SalesOrder.quote_id == q.id)))


def _quote_blockers(db: Session, q: Quote) -> list[str]:
    alive = [o.code for o in _quote_orders(db, q) if o.status != "cancelled"]
    if alive:
        return [f"이 견적으로 만든 발주서 {', '.join(alive)}을(를) 먼저 취소해 주세요."]
    return []


def _quote_effects(db: Session, q: Quote) -> list[str]:
    out = ["정해진 품목 코드·디자인은 그대로 둬요."]
    gone = [o.code for o in _quote_orders(db, q)]
    if gone:
        out.append(
            f"취소한 발주서 {', '.join(gone)}은(는) 그대로 남아요. 다시 바꾸면 새 발주서가 생겨요."
        )
    return out


def _quote_do(_db: Session, q: Quote, _reason: str) -> None:
    q.status = "sent"


# ================================================================ 디자인 의뢰


def _request_designs(db: Session, req: DesignRequest) -> list[Design]:
    items = select(DesignRequestItem.id).where(DesignRequestItem.request_id == req.id)
    return list(db.scalars(select(Design).where(Design.request_item_id.in_(items))))


def _busy_elsewhere(db: Session, req: DesignRequest) -> list[str]:
    """다시 진행 중이 되면 걸리는 것: 같은 제품(판)·같은 견적의 다른 진행 중 의뢰 (같은 종류)."""
    out = []
    for ri in req.items:
        if req.kind == "die":
            ds = req_svc.dieline_of(ri)  # 칼선 의뢰 = 칼선 (12/29)
            other = req_svc.active_dieline_request_of(db, ds.id, exclude_request_id=req.id)
            code = ds.code
        else:
            other = req_svc.active_request_of(db, ri.item_id or 0, exclude_request_id=req.id)
            code = req_svc.item_of(ri).code
        if other is not None:
            out.append(f"{code}이(가) 진행 중인 의뢰 {other.code}에 들어 있어요.")
    if req.quote_id:
        other = req_svc.active_request_of_quote(db, req.quote_id, req.kind)
        if other is not None and other.id != req.id:
            out.append(
                f"같은 견적의 {req_svc.kind_label(req)} {other.code}이(가) 진행 중이에요"
                " (견적 하나에 종류마다 의뢰 하나)."
            )
    return out


def _return_blockers(db: Session, req: DesignRequest) -> list[str]:
    started = [d.code for d in _request_designs(db, req)]
    if started:
        return [f"디자인 작업 {', '.join(started)}을(를) 이미 시작했어요."]
    return _busy_elsewhere(db, req) if req.status == "confirmed" else []


def _return_do(_db: Session, req: DesignRequest, reason: str) -> None:
    req.status = "returned"
    req.return_reason = reason


def _stopped_from(db: Session, req: DesignRequest) -> str | None:
    """중지 직전 상태: 마지막 「상태: X → 중지」 기록에서 찾는다."""
    stop = sales_rules.REQUEST_STATUS["stopped"]
    content = db.scalar(
        select(ActivityLog.content)
        .where(
            ActivityLog.entity == "design_request",
            ActivityLog.entity_id == req.id,
            ActivityLog.kind == "status",
            ActivityLog.content.like(f"{STATUS_PREFIX}% → {stop}"),
        )
        .order_by(ActivityLog.id.desc())
        .limit(1)
    )
    if content is None:
        return None
    old = content.removeprefix(STATUS_PREFIX).rsplit(" → ", 1)[0]
    found = [k for k, v in sales_rules.REQUEST_STATUS.items() if v == old]
    return found[0] if found and found[0] in sales_rules.REQUEST_ACTIVE else None


def _unstop_request_blockers(db: Session, req: DesignRequest) -> list[str]:
    out = []
    if _stopped_from(db, req) is None:
        out.append("중지 전 상태를 기록에서 찾을 수 없어요.")
    decided = [t.code for t in die.die_tasks(db, request_id=req.id) if t.cost_decided_at]
    if decided:
        out.append(f"목형 {', '.join(decided)}의 비용 처리를 이미 정했어요.")
    return out + _busy_elsewhere(db, req)


def _unstop_request_effects(db: Session, req: DesignRequest) -> list[str]:
    tasks = [t.code for t in die.die_tasks(db, request_id=req.id)]
    if tasks:
        return [f"목형 {', '.join(tasks)}은(는) 비용 처리 결정 없이 계속 써요."]
    return []


def _unstop_request_do(db: Session, req: DesignRequest, _reason: str) -> None:
    prev = _stopped_from(db, req)
    assert prev is not None
    req.status = prev


def _request_people(db: Session, req: DesignRequest) -> list[int]:
    return _ids(req.created_by, req.assignee_id, req.designer_id)


# ================================================================ 디자인


def _newer(db: Session, d: Design) -> list[str]:
    codes = db.scalars(
        select(Design.code).where(Design.item_id == d.item_id, Design.version > d.version)
    ).all()
    if codes:
        return [f"더 새 버전 {', '.join(codes)}이(가) 있어요."]
    return []


def _item_lines(db: Session, d: Design) -> list[SalesOrderLine]:
    return list(
        db.scalars(
            select(SalesOrderLine).where(
                SalesOrderLine.item_id == d.item_id, SalesOrderLine.status != "cancelled"
            )
        )
    )


def _unfix_blockers(db: Session, d: Design) -> list[str]:
    out = _newer(db, d)
    started = planning.plate_started_lines(db, _item_lines(db, d))
    if started:
        out.append(
            f"이 품목의 출력(또는 인쇄)을 시작한 Job이 있어요 (발주서 라인 {len(started)}개)."
        )
    return out


def _due_lines(db: Session, d: Design) -> list[SalesOrderLine]:
    return [
        ln
        for ln in _item_lines(db, d)
        if ln.released_at is None and ln.due_confirmed_at is not None
    ]


def _unfix_effects(db: Session, d: Design) -> list[str]:
    out = ["확정 일시를 지워요. 품목 인쇄 사양 확정과 디자인비 기록은 그대로 둬요."]
    lines = _due_lines(db, d)
    if lines:
        codes = sorted({db.get(SalesOrder, ln.order_id).code for ln in lines})  # type: ignore[union-attr]
        out.append(f"발주서 {', '.join(codes)}의 납기 확정을 풀어요. 영업이 다시 확정해요.")
    return out


def _unfix_do(db: Session, d: Design, _reason: str) -> None:
    d.status, d.fixed_at = "confirmed", None
    sales_svc.reset_due(db, _item_lines(db, d), f"디자인 {d.code} 확정 취소")


def _design_before_stop(db: Session, d: Design) -> str:
    """디자인은 상태 기록이 없어 남은 값으로 중지 전 상태를 정한다."""
    if d.fixed_at:
        return "fixed"
    if d.confirmed_at:
        return "confirmed"
    if d.proofs:
        last = d.proofs[-1]
        return "sent" if last.result is None else "revision"
    started = db.scalar(
        select(ActivityLog.id).where(
            ActivityLog.entity == "design",
            ActivityLog.entity_id == d.id,
            ActivityLog.content == "작업 시작",
        )
    )
    return "working" if started else "received"


def _unstop_design_blockers(db: Session, d: Design) -> list[str]:
    out = _newer(db, d)
    other = db.scalars(
        select(Design.code).where(
            Design.item_id == d.item_id,
            Design.id != d.id,
            Design.status.in_(sales_rules.DESIGN_OPEN),
        )
    ).all()
    if other:
        out.append(f"같은 품목에 진행 중인 디자인 {', '.join(other)}이(가) 있어요.")
    return out


def _unstop_design_do(db: Session, d: Design, _reason: str) -> None:
    d.status = _design_before_stop(db, d)


def _design_people(db: Session, d: Design) -> list[int]:
    return _ids(d.designer_id, *sales_svc._design_sales_users(db, d))


# ================================================================ 판 구성: 중지 취소


def _unstop_layout_blockers(db: Session, lay: Layout) -> list[str]:
    if lay.code_pending:
        return ["견적에서 다시 묶으며 중지한 임시 판 구성이에요."]
    newer = db.scalar(
        select(func.max(Layout.layout_version)).where(
            Layout.customer_id == lay.customer_id, Layout.serial == lay.serial
        )
    )
    if newer and newer > lay.layout_version:
        return [f"더 새 버전(v{newer})이 있어요."]
    return []


def _unstop_layout_do(_db: Session, lay: Layout, _reason: str) -> None:
    lay.status = "confirmed" if lay.confirmed_at else "draft"


# ================================================================ 발주서: 1차 확정 취소


def _order_lines(o: SalesOrder) -> list[SalesOrderLine]:
    return [ln for ln in o.lines if ln.status != "cancelled"]


def _unconfirm_blockers(db: Session, o: SalesOrder) -> list[str]:
    out = []
    lines = _order_lines(o)
    if any(ln.released_at or ln.status not in ("registered", "confirmed") for ln in lines):
        out.append("생산 확정한 라인이 있어요. 생산 확정 뒤는 생산리더가 정하는 일이에요.")
    jobs = db.scalars(select(Job.code).where(Job.order_id == o.id)).all()
    if jobs:
        out.append(f"Job {', '.join(jobs)}이(가) 있어요.")
    ids = [ln.id for ln in o.lines]
    pos = db.scalar(
        select(func.count(PurchaseOrderLine.id)).where(
            PurchaseOrderLine.status != "cancelled",
            (PurchaseOrderLine.preorder_order_id == o.id)
            | PurchaseOrderLine.order_line_id.in_(ids),
        )
    )
    if pos:
        out.append(f"이 발주서에 걸린 발주·선발주 줄이 {pos}개 있어요. 먼저 취소해 주세요.")
    if db.scalar(select(func.count(Requirement.id)).where(Requirement.order_id == o.id)):
        out.append("자재 소요가 계산돼 있어요.")
    ships = db.scalars(
        select(Shipment.code).where(Shipment.order_id == o.id, Shipment.status != "cancelled")
    ).all()
    if ships:
        out.append(f"출하 {', '.join(ships)}이(가) 있어요.")
    return out


def _unconfirm_effects(_db: Session, o: SalesOrder) -> list[str]:
    lines = _order_lines(o)
    dues = [ln for ln in lines if ln.due_confirmed_at]
    out = [f"라인 {len(lines)}개를 「확정」 → 「등록」으로 바꿔요."]
    if dues:
        out.append(f"납기 확정 {len(dues)}개와 처음 확정한 납기를 지워요.")
    out.append("나간 품목 코드와 품목 확정은 그대로 둬요.")
    return out


def _unconfirm_do(_db: Session, o: SalesOrder, _reason: str) -> None:
    o.status, o.confirmed_at, o.confirmed_by = "draft", None, None
    for ln in _order_lines(o):
        ln.status = "registered"
        ln.due_confirmed_at = ln.due_confirmed_by = None
        ln.due_ready_notified_at = None
        ln.first_due_date = None


def _order_people(_db: Session, o: SalesOrder) -> list[int]:
    return _ids(o.created_by, o.confirmed_by)


# ================================================================ 출력: 완료·시작 취소


def _is_plate(wo: WorkOrder) -> bool:
    return wo.process_code == planning.PLATE


def _plate_blockers(db: Session, wo: WorkOrder) -> list[str]:
    job = db.get(Job, wo.job_id)
    assert job is not None
    printing = planning.wo_of(job, planning.PRINT)
    if printing is not None and _has_result(db, printing):
        return ["인쇄 실적이 들어가 있어요."]
    if wo.is_outsourced and _has_result(db, wo):
        return ["출력소가 넣은 실적이 있어요."]
    return []


def _has_result(db: Session, wo: WorkOrder) -> bool:
    return bool(
        db.scalar(select(func.count(WorkResult.id)).where(WorkResult.work_order_id == wo.id))
    )


def _undone_effects(_db: Session, _wo: WorkOrder) -> list[str]:
    return ["완료 시각과 출력 실적을 지우고, 뺀 판재를 재고로 되돌려요."]


def _undone_do(db: Session, wo: WorkOrder, _reason: str) -> None:
    mes.undo_plate(db, wo)  # 완료 때 남긴 출력 실적·판재 차감도 되돌린다 (12/31)
    wo.status, wo.done_at = "working", None


def _unstart_blockers(db: Session, wo: WorkOrder) -> list[str]:
    if _has_result(db, wo):
        return ["출력 실적이 들어가 있어요."]
    return _plate_blockers(db, wo)


def _unstart_do(_db: Session, wo: WorkOrder, _reason: str) -> None:
    wo.status, wo.started_at = "waiting", None


def _plate_people(db: Session, _wo: WorkOrder) -> list[int]:
    return _holders(db, prod_perm.PLATE_EDIT, prod_perm.PLAN_EDIT)


# ================================================================ 정산서: 확정 취소


def _close_of(db: Session, s: Settlement) -> MonthClose | None:
    return db.scalar(select(MonthClose).where(MonthClose.month == s.month))


def _unsettle_blockers(db: Session, s: Settlement) -> list[str]:
    mc = _close_of(db, s)
    if mc is not None and mc.lock_at is not None:
        return [f"{s.month}은(는) 마감 잠금된 달이에요. 경리리더가 잠금을 푼 뒤에 해 주세요."]
    return []


def _unsettle_effects(db: Session, s: Settlement) -> list[str]:
    out = [
        "확정 일시를 지워요. 금액·줄은 그대로예요.",
        f"협력사 {s.partner.name}의 포털 정산서 목록에서 빠지고, 협력사에 알려요.",
    ]
    mc = _close_of(db, s)
    if mc is not None and mc.settle_at is not None:
        out.append("월 마감 「정산 확정」 단계를 끝낸 달이에요. 정산서를 다시 확정해 주세요.")
    return out


def _unsettle_do(_db: Session, s: Settlement, _reason: str) -> None:
    s.status, s.confirmed_at = "draft", None


def _settle_people(db: Session, s: Settlement) -> list[int]:
    # 금액이 바뀌는 되돌리기: 승인 없이 처리하고 정산 담당·마감 담당(경리리더)에 알린다 (3장 12번)
    return _holders(db, cost_perm.SETTLE_KIND[s.kind], cost_perm.SETTLE, cost_perm.CLOSE)


# ================================================================ 목록


def _const(value: str) -> Callable[[Session, Any], str]:
    return lambda _db, _o: value


def _none(_db: Session, _o: Any) -> list[str]:
    return []


ACTIONS: list[Action] = [
    Action(
        "quote.reopen", "quote", "발주서 → 제출로 되돌리기",
        lambda q: q.status == "won", _const("sent"),
        _quote_blockers, _quote_effects, _quote_do,
        lambda _db, q: _ids(q.created_by),
    ),
    Action(
        "request.return", "design_request", "보완 요청으로 되돌리기",
        lambda r: r.kind == "design" and r.status in ("accepted", "working", "confirmed"),
        _const("returned"),
        _return_blockers,
        lambda _db, _r: ["사유가 보완 요청 내용으로 영업에 보여요."],
        _return_do, _request_people,
    ),
    Action(
        "request.unstop", "design_request", "중지 취소",
        lambda r: r.status == "stopped",
        lambda db, r: _stopped_from(db, r) or "stopped",
        _unstop_request_blockers, _unstop_request_effects, _unstop_request_do, _request_people,
    ),
    Action(
        "design.unfix", "design", "확정 취소",
        lambda d: d.status == "fixed", _const("confirmed"),
        _unfix_blockers, _unfix_effects, _unfix_do, _design_people,
    ),
    Action(
        "design.unstop", "design", "중지 취소",
        lambda d: d.status == "stopped", _design_before_stop,
        _unstop_design_blockers, _none, _unstop_design_do, _design_people,
    ),
    Action(
        "layout.unstop", "layout", "중지 취소",
        lambda lay: lay.status == "stopped",
        lambda _db, lay: "confirmed" if lay.confirmed_at else "draft",
        _unstop_layout_blockers, _none, _unstop_layout_do,
        lambda db, lay: _ids(lay.created_by, *_holders(db, md_perm.LAYOUT_EDIT)),
    ),
    Action(
        "order.unconfirm", "sales_order", "1차 확정 취소",
        lambda o: o.status == "confirmed", _const("draft"),
        _unconfirm_blockers, _unconfirm_effects, _unconfirm_do, _order_people,
    ),
    Action(
        "plate.undone", "work_order", "출력 완료 취소",
        lambda w: _is_plate(w) and w.status == "done", _const("working"),
        _plate_blockers, _undone_effects, _undone_do, _plate_people,
    ),
    Action(
        "plate.unstart", "work_order", "출력 시작 취소",
        lambda w: _is_plate(w) and w.status == "working", _const("waiting"),
        _unstart_blockers, lambda _db, _w: ["시작 시각을 지워요."],
        _unstart_do, _plate_people,
    ),
    Action(
        "settlement.unconfirm", "settlement", "확정 취소",
        lambda s: s.status == "confirmed", _const("draft"),
        _unsettle_blockers, _unsettle_effects, _unsettle_do, _settle_people,
        partner=lambda s: s.partner_id,
    ),
]  # fmt: skip
BY_KEY = {a.key: a for a in ACTIONS}
assert len(BY_KEY) == len(ACTIONS)


@dataclass
class Option:
    action: Action
    before: str  # 지금 상태 이름
    after: str  # 되돌린 뒤 상태 이름
    blockers: list[str]
    effects: list[str]

    @property
    def key(self) -> str:
        return self.action.key


def options(db: Session, doc: docs.Doc) -> list[Option]:
    """이 문서에서 할 수 있는(또는 막힌) 되돌리기."""
    out = []
    for a in ACTIONS:
        if a.entity != doc.entity or not a.applies(doc.obj):
            continue
        out.append(
            Option(
                a,
                doc.status,
                _status_name(doc.entity, a.target(db, doc.obj)),
                a.blockers(db, doc.obj),
                a.effects(db, doc.obj),
            )
        )
    return out


def run(db: Session, doc: docs.Doc, key: str, reason: str, requester_id: int | None) -> Option:
    """되돌린다. 막히면 BusinessError. 처리한 내용을 돌려준다."""
    reason = (reason or "").strip()
    if not reason:
        raise BusinessError("사유를 넣어 주세요.")
    requester = db.get(AppUser, requester_id) if requester_id else None
    if requester is None or requester.kind != "internal":
        raise BusinessError("요청한 사람을 골라 주세요.", "담당자가 관리자에게 요청해 되돌려요.")
    opt = next((o for o in options(db, doc) if o.key == key), None)
    if opt is None:
        raise BusinessError(
            "지금 상태에서는 할 수 없는 처리예요.", "화면을 새로 고쳐 다시 봐 주세요."
        )
    if opt.blockers:
        raise BusinessError(opt.blockers[0])
    a = opt.action
    people = a.people(db, doc.obj)  # 처리 전에 (확정자 등이 지워진다)
    a.do(db, doc.obj, reason)
    db.flush()

    text = (
        f"{LABEL}: {a.label} ({opt.before} → {opt.after}). 사유: {reason} / 요청: {requester.name}"
    )
    target = docs.note_target(db, doc)
    if target is not None:
        activity.add(db, target, text, kind="status")
    audit.record(db, "admin_revert", doc.entity, doc.obj.id, summary=f"{doc.code} {text}")

    me = current_actor().user_id
    users = [u for u in _ids(*people, requester.id) if u != me]
    title = f"[{LABEL}] {doc.kind.label} {doc.code} {a.label}"
    body = f"{opt.before} → {opt.after}. 사유: {reason} (요청 {requester.name})"
    if users:
        notify.notify(
            db, "admin_revert", title, body=body, link=doc.url,
            entity=doc.entity, entity_id=doc.obj.id, user_ids=users,
        )  # fmt: skip
    partner_id = a.partner(doc.obj)
    if partner_id:
        notify.notify(
            db, "admin_revert", f"{doc.kind.label} {doc.code} 확정 취소",
            body=f"정산서를 다시 확인해 확정해요. 사유: {reason}", link="/settlements",
            entity=doc.entity, entity_id=doc.obj.id, partner_ids=[partner_id],
        )  # fmt: skip
    return opt
