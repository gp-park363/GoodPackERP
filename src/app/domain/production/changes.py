"""생산 확정 뒤 변경 요청·승인 (12/18 프로세스 잠금).

생산으로 넘어간 뒤에는 영업이 바로 바꾸지 않고 요청한다. 생산관리 중 권한자(추가 역할
production_change)가 Job·발주를 보고 승인하면 그때 반영하고, 반려하면 사유를 남긴다.

- 수량·납기 변경·라인 취소: 생산 확정한 발주서 라인 (sales.released)
- 공정 추가·변경·삭제: 생산 확정했고 아직 생산이 끝나지 않은 라인이 있는 품목
- 거꾸로 생산관리의 공정 조정 (사내/외주·외주처·세부 공정·순서)은 영업이 승인한다 (12/18)
- 생산 확정된 Job의 외주 작업지시를 자체로 돌리거나 업체를 바꾸는
  것도 영업(발주서 담당) 승인 (12/18).
  생산 확정된 품목의 공정은 영업이 고치지 않는다 (요청도 없음, 12/18 2차)
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit, clock, notify, setting
from app.core.auth.service import users_with_permission, users_with_role
from app.core.context import current_actor
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import permissions as md_perm
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import service as md
from app.domain.masterdata.models import (
    Item,
    Partner,
    Process,
    ProcessDetail,
    ProductComponent,
    RoutingLine,
)
from app.domain.production import permissions as perm
from app.domain.production.models import ChangeRequest, Job, JobItem, WorkOrder, WorkPlan
from app.domain.sales import service as sales
from app.domain.sales.models import SalesOrder, SalesOrderLine

KIND = {
    "qty": "수량 변경",
    "due": "납기 변경",
    "cancel_line": "라인 취소",
    "routing_add": "공정 추가",
    "routing_update": "공정 변경",
    "routing_delete": "공정 삭제",
    "routing_adjust": "공정 조정",
    "wo_outsource": "외주 변경",
    "supplement": "부족분 추가 생산",
    "cancel_order": "발주서 전체 취소",
    "component_add": "구성품 추가",
    "component_update": "구성품 변경",
    "component_delete": "구성품 삭제",
    "revision_swap": "리비전으로 바꾸기",
}
COMPONENT_KINDS = ("component_add", "component_update", "component_delete")
# 승인하는 쪽: 생산관리 중 권한자 (추가 역할) / 영업 (공정 등록·수정 권한)
SIDE_PERM = {"production": perm.CHANGE_APPROVE, "sales": md_perm.ROUTING_EDIT}
SIDE_KINDS = {
    # 공정 추가·변경·삭제(영업 요청)는 12/18 2차에 없앴다: 생산 확정된 공정은 영업이 고치지 않는다.
    # 지난 요청 표시·처리를 위해 종류는 남긴다
    # 부족분 추가 생산(보충 Job)은 생산관리 요청 → 생산리더 승인 (12/18)
    "production": (
        "qty",
        "due",
        "cancel_line",
        "routing_add",
        "routing_update",
        "routing_delete",
        "supplement",
        "cancel_order",
        *COMPONENT_KINDS,
        "revision_swap",  # 진행 중 발주서에 새 리비전 (12/25 Q3): 생산리더 승인
    ),
    "sales": ("routing_adjust", "wo_outsource"),
}
SIDE_LABEL = {"production": "생산관리", "sales": "영업"}

# 게시판 (12/25 결정 Q2): 요청이 생기면 게시판 글이 생기고, 승인·반려·철회하면 그 글에 남는다.
# 게시판이 등록한다 (board/hooks.py). (db, 요청)
CREATED_HOOKS: list[Callable[[Session, ChangeRequest], None]] = []
DECIDED_HOOKS: list[Callable[[Session, ChangeRequest], None]] = []


def board_link(cr: ChangeRequest) -> str:
    """요청 알림이 여는 곳: 그 요청의 게시판 글."""
    return f"/board/change/{cr.id}"


def side_of(cr: ChangeRequest) -> str:
    return "sales" if cr.kind in SIDE_KINDS["sales"] else "production"


def approver_perm(cr: ChangeRequest) -> str:
    return SIDE_PERM[side_of(cr)]


def deciders(db: Session, cr: ChangeRequest) -> list[int]:
    """승인할 사람. 공정 조정은 영업 중 그 품목을 등록한 사람만 (12/18 "자신의 건만").
    등록한 사람이 영업 권한이 없으면(퇴사·이동) 영업 누구나."""
    ids = users_with_permission(db, approver_perm(cr), explicit=True)
    if cr.kind == "wo_outsource":  # 작업지시 외주 변경: 그 발주서의 영업 담당 (12/18)
        o = db.get(SalesOrder, cr.order_id) if cr.order_id else None
        if o is not None and o.created_by in ids:
            return [o.created_by]
        return ids
    if cr.kind == "routing_adjust":
        item = db.get(Item, cr.item_id) if cr.item_id else None
        if item is not None and item.created_by in ids:
            return [item.created_by]
    return ids


def may_decide(db: Session, cr: ChangeRequest, user_id: int, perms: frozenset[str]) -> bool:
    if "*" in perms:  # 시스템 관리자
        return True
    return user_id in deciders(db, cr)


STATUS = {"pending": "승인 대기", "approved": "승인", "rejected": "반려", "withdrawn": "철회"}
STATUS_CHIP = {
    "pending": "chip-orange",
    "approved": "chip-green",
    "rejected": "chip-red",
    "withdrawn": "chip-grey",
}
_DECIMAL_KEYS = ("qty", "loss_rate")
# 생산이 끝났거나 취소된 라인은 공정 잠금 대상이 아니다
_LINE_DONE = ("produced", "shipped", "cancelled")


def _dump(values: dict[str, Any]) -> dict[str, Any]:
    return {k: (str(v) if isinstance(v, Decimal) else v) for k, v in values.items()}


def _load(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        k: (Decimal(v) if k in _DECIMAL_KEYS and v is not None else v) for k, v in payload.items()
    }


def _n(q: Decimal) -> str:
    return format(Decimal(q).normalize(), ",f")


# ---------------------------------------------------------------- 잠금 판단


def routing_locked(db: Session, item_id: int) -> bool:
    """이 품목이 생산 중이면 (생산 확정했고 끝나지 않은 고객
    발주 라인) 공정 변경은 승인을 거친다."""
    return (
        db.scalar(
            select(SalesOrderLine.id)
            .join(SalesOrder, SalesOrder.id == SalesOrderLine.order_id)
            .where(
                SalesOrderLine.item_id == item_id,
                SalesOrderLine.released_at.is_not(None),
                SalesOrderLine.status.notin_(_LINE_DONE),
                SalesOrder.status == "confirmed",
            )
            .limit(1)
        )
        is not None
    )


def pending(
    db: Session,
    *,
    order_id: int | None = None,
    item_id: int | None = None,
    side: str | None = None,
) -> list[ChangeRequest]:
    q = select(ChangeRequest).where(ChangeRequest.status == "pending")
    if side is not None:
        q = q.where(ChangeRequest.kind.in_(SIDE_KINDS[side]))
    if order_id is not None:
        q = q.where(ChangeRequest.order_id == order_id)
    if item_id is not None:
        q = q.where(ChangeRequest.item_id == item_id)
    return list(db.scalars(q.order_by(ChangeRequest.id)))


def for_order(db: Session, order_id: int, limit: int = 20) -> list[ChangeRequest]:
    """발주서 화면: 이 발주서의 변경 요청 (대기 먼저, 최근 것부터)."""
    rows = db.scalars(
        select(ChangeRequest)
        .where(ChangeRequest.order_id == order_id)
        .order_by(ChangeRequest.id.desc())
        .limit(limit)
    )
    return sorted(rows, key=lambda r: r.status != "pending")


def for_item(
    db: Session, item_id: int, limit: int = 20, prefix: str = "routing_"
) -> list[ChangeRequest]:
    rows = db.scalars(
        select(ChangeRequest)
        .where(ChangeRequest.item_id == item_id, ChangeRequest.kind.like(f"{prefix}%"))
        .order_by(ChangeRequest.id.desc())
        .limit(limit)
    )
    return sorted(rows, key=lambda r: r.status != "pending")


def listing(
    db: Session, side: str, status: str | None = "pending", limit: int = 200
) -> list[ChangeRequest]:
    q = select(ChangeRequest).where(ChangeRequest.kind.in_(SIDE_KINDS[side]))
    if status:
        q = q.where(ChangeRequest.status == status)
    return list(db.scalars(q.order_by(ChangeRequest.id.desc()).limit(limit)))


def get(db: Session, req_id: int) -> ChangeRequest:
    cr = db.get(ChangeRequest, req_id)
    if cr is None:
        raise NotFoundError("변경 요청을 찾을 수 없어요.")
    return cr


# ---------------------------------------------------------------- 요청


def _no_dup(db: Session, **where: int | None) -> None:
    q = select(ChangeRequest.id).where(ChangeRequest.status == "pending")
    for k, v in where.items():
        q = q.where(getattr(ChangeRequest, k) == v)
    if db.scalar(q.limit(1)):
        raise BusinessError(
            "이미 승인 대기 중인 변경 요청이 있어요.",
            "기다리거나, 요청을 철회하고 다시 요청해 주세요.",
        )


def _no_dup_line(db: Session, line_id: int, kind: str) -> None:
    """발주서 라인: 같은 종류가 대기 중이면 막는다. 취소는 다른 요청과 같이 둘 수 없다."""
    q = select(ChangeRequest.id).where(
        ChangeRequest.status == "pending", ChangeRequest.order_line_id == line_id
    )
    if kind != "cancel_line":
        q = q.where(ChangeRequest.kind.in_((kind, "cancel_line")))
    if db.scalar(q.limit(1)):
        raise BusinessError(
            "이미 승인 대기 중인 변경 요청이 있어요.",
            "기다리거나, 요청을 철회하고 다시 요청해 주세요.",
        )


def _create(db: Session, cr: ChangeRequest) -> ChangeRequest:
    db.add(cr)
    db.flush()
    for hook in CREATED_HOOKS:
        hook(db, cr)
    me = current_actor().user_id
    ids = [u for u in deciders(db, cr) if u != me]
    if ids:
        notify.notify(
            db,
            "production.change_request",
            f"변경 승인 요청 ({KIND[cr.kind]}): {cr.summary}",
            body=cr.reason,
            link=board_link(cr),
            entity="change_request",
            entity_id=cr.id,
            user_ids=ids,
        )
    audit.record(
        db, "request", "change_request", cr.id, summary=f"{KIND[cr.kind]} {cr.summary}"[:500]
    )
    return cr


def _reason(reason: str | None) -> str | None:
    return (reason or "").strip() or None


def request_qty(
    db: Session, o: SalesOrder, line: SalesOrderLine, qty: Decimal, reason: str | None = None
) -> ChangeRequest:
    if not sales.released(o, line) or line.status == "cancelled":
        raise BusinessError("생산 확정한 라인만 수량 변경을 요청해요. 그 전이면 바로 고쳐요.")
    if qty <= 0:
        raise BusinessError("수량은 0보다 커야 해요.")
    if qty == line.qty:
        raise BusinessError("지금 수량과 같아요.")
    _no_dup_line(db, line.id, "qty")
    return _create(
        db,
        ChangeRequest(
            kind="qty",
            order_id=o.id,
            order_line_id=line.id,
            item_id=line.item_id,
            payload=_dump({"qty": qty, "old_qty": line.qty}),
            summary=f"{o.code} {line.item.code} 수량 {_n(line.qty)} → {_n(qty)}",
            reason=_reason(reason),
        ),
    )


def request_due(
    db: Session, o: SalesOrder, line: SalesOrderLine, due: date, reason: str | None = None
) -> ChangeRequest:
    if line.demand_kind == "bom":
        raise BusinessError("구성품 라인의 납기는 상위 라인을 따라가요.")
    if not sales.released(o, line) or line.status == "cancelled":
        raise BusinessError("생산 확정한 라인만 납기 변경을 요청해요. 그 전이면 바로 고쳐요.")
    if due == line.due_date:
        raise BusinessError("지금 납기와 같아요.")
    _no_dup_line(db, line.id, "due")
    return _create(
        db,
        ChangeRequest(
            kind="due",
            order_id=o.id,
            order_line_id=line.id,
            item_id=line.item_id,
            payload={"due_date": due.isoformat(), "old": str(line.due_date or "")},
            summary=f"{o.code} {line.item.code} 납기 {line.due_date or '없음'} → {due}",
            reason=_reason(reason),
        ),
    )


def request_cancel(
    db: Session, o: SalesOrder, line: SalesOrderLine, reason: str | None = None
) -> ChangeRequest:
    if line.demand_kind == "bom":
        raise BusinessError("구성품 라인은 상위 라인을 취소하면 같이 취소돼요.")
    if not sales.released(o, line) or line.status == "cancelled":
        raise BusinessError("생산 확정한 라인만 취소를 요청해요. 그 전이면 바로 취소해요.")
    _no_dup_line(db, line.id, "cancel_line")
    return _create(
        db,
        ChangeRequest(
            kind="cancel_line",
            order_id=o.id,
            order_line_id=line.id,
            item_id=line.item_id,
            payload={},
            summary=f"{o.code} {line.item.code} {line.item.name} 라인 취소",
            reason=_reason(reason),
        ),
    )


def request_revision_swap(
    db: Session, o: SalesOrder, line: SalesOrderLine, new: Item, reason: str | None = None
) -> ChangeRequest:
    """진행 중 발주서 라인을 새 리비전으로 (12/25 Q3): 게시판 변경 요청 글 → 생산리더 승인.
    생산 확정 전이면 요청 없이 라인을 바로 고친다."""
    if line.demand_kind == "bom":
        raise BusinessError("구성품 라인은 상위 라인을 따라가요.")
    if not sales.released(o, line) or line.status == "cancelled":
        raise BusinessError(
            "생산 확정한 라인만 리비전 바꾸기를 요청해요.", "그 전이면 라인을 바로 고쳐요."
        )
    if new.id not in {r.id for r in sales.newer_revisions(db, line)}:
        raise BusinessError(f"{line.item.code}의 뒤 리비전을 골라 주세요.")
    _no_dup_line(db, line.id, "revision_swap")
    return _create(
        db,
        ChangeRequest(
            kind="revision_swap",
            order_id=o.id,
            order_line_id=line.id,
            item_id=line.item_id,
            payload={"item_id": new.id, "old_item_id": line.item_id},
            summary=f"{o.code} {line.item.code} → 리비전 {new.code} {new.name}",
            reason=_reason(reason),
        ),
    )


def _routing_desc(db: Session, v: dict[str, Any]) -> str:
    proc = db.get(Process, v.get("process_code"))
    detail = db.get(ProcessDetail, v["process_detail_id"]) if v.get("process_detail_id") else None
    out = f"{v.get('seq')} {v.get('process_code')} {proc.name if proc else ''}".rstrip()
    if detail:
        out += f" {detail.name}"
    if v.get("is_outsourced"):
        partner = db.get(Partner, v["partner_id"]) if v.get("partner_id") else None
        return out + f" · 외주 {partner.name if partner else ''}".rstrip()
    return out + " · 사내"


def _routing_line(db: Session, line_id: int | None) -> RoutingLine:
    line = db.get(RoutingLine, line_id) if line_id else None
    if line is None:
        raise BusinessError("공정 줄이 이미 없어요.", "공정 탭을 새로 열어 확인해 주세요.")
    return line


def request_routing_adjust(
    db: Session,
    line: RoutingLine,
    values: dict[str, Any],
    reason: str | None = None,
    *,
    item: Item | None = None,
) -> ChangeRequest | None:
    """생산관리의 공정 조정 → 영업 승인 (12/18). 바뀌는 게 없으면 요청하지 않는다."""
    extra = sorted(k for k in values if k not in md.ROUTING_ADJUSTABLE)
    if extra:
        raise BusinessError(
            "생산은 사내/외주·외주처·세부 공정·순서만 고칠 수 있어요.",
            "공정을 더하거나 빼려면 영업에 요청해 주세요.",
        )
    if all(getattr(line, k) == v for k, v in values.items()):
        return None
    md.check_routing_update(db, line, dict(values))
    _no_dup(db, routing_line_id=line.id)
    item = item if item is not None and md.line_of_item(item, line) else _line_item(db, line)
    after = {k: getattr(line, k) for k in ("seq", "process_code", "process_detail_id")}
    after |= {"is_outsourced": line.is_outsourced, "partner_id": line.partner_id} | values
    summary = f"{item.code} {item.name} 공정 조정: {md.routing_label(line)}"
    summary += f" → {_routing_desc(db, after)}{_cost_preview(db, item, line, values)}"
    return _create(
        db,
        ChangeRequest(
            kind="routing_adjust",
            item_id=item.id,
            routing_line_id=line.id,
            payload=_dump(values),
            summary=summary,
            reason=_reason(reason),
        ),
    )


def _line_item(db: Session, line: RoutingLine) -> Item:
    """공정 줄의 제품: 판의 줄(분할 전)이면 그 판을 기준 판으로 쓰는 첫 제품 (12/24).
    화면에서 연 제품이 있으면 그 제품 (request_routing_adjust의 item)."""
    item = db.get(Item, line.item_id) if line.item_id else None
    if item is None:
        users = md.plate_users(db, line.layout_id)
        if not users:
            raise BusinessError("이 공정 줄을 쓰는 제품이 없어요.")
        item = users[0]
    return item


def _cost_preview(db: Session, item: Item, line: RoutingLine, values: dict[str, Any]) -> str:
    """영업이 판단하게 개당 원가 전후를 붙인다: 잠깐 바꿔 계산하고 되돌린다."""
    before = sales.item_unit_cost(db, item)
    if before is None:
        return ""
    sp = db.begin_nested()
    try:
        md.adjust_routing_line(db, line, dict(values))
        after = sales.item_unit_cost(db, item)
    finally:
        sp.rollback()
    if after is None or after == before:
        return ""
    diff = after - before
    return (
        f" · 기준 {sales.REF_QTY:,}EA 개당 원가 {before:,.2f} → {after:,.2f}원"
        f" ({'+' if diff >= 0 else ''}{diff:,.2f})"
    )


def _wo_check(db: Session, wo: WorkOrder, is_outsourced: bool, partner_id: int | None) -> Any:
    """작업처 변경 조건: 착수 전, 자재가 외주처로 나가기 전. 바뀌는 게 있어야 한다.
    외주 → 자체 생산·다른 외주처, 자체 생산 → 외주 (12/23). Split 공정은 바꾸지 않는다.
    사내 작업은 작업계획이 진행·완료면 안 된다. 돌려주는 값 = 지금 외주 발주 (없으면 None)."""
    from app.domain.mes import service as mes
    from app.domain.mes.models import LotMove

    if wo.status != "waiting":
        raise BusinessError("착수 전 작업지시만 바꿀 수 있어요.")
    if mes.is_split(wo):
        raise BusinessError("Split 공정(탈지·싸바리)은 작업처를 바꿀 수 없어요.")
    if not wo.is_outsourced:
        if not is_outsourced:
            raise BusinessError("이미 자체 생산이에요.")
        plan = db.scalar(select(WorkPlan).where(WorkPlan.work_order_id == wo.id))
        if plan is not None and plan.status not in ("planned", "confirmed"):
            raise BusinessError("작업계획이 이미 진행 중이에요.")
    os = mes.os_of(db, wo)
    if os is not None:
        if os.status == "done":
            raise BusinessError(f"외주 발주 {os.code}이(가) 이미 완료됐어요.")
        moved = db.scalar(
            select(LotMove.id).where(
                LotMove.outsource_order_id == os.id, LotMove.status != "cancelled"
            )
        )
        if moved:
            raise BusinessError(
                f"자재가 이미 {os.partner.name}(으)로 나갔어요.",
                "받아 온 뒤에 바꿔 주세요.",
            )
    proc = db.get(Process, wo.process_code)
    assert proc is not None
    if is_outsourced:
        partner = db.get(Partner, partner_id) if partner_id else None
        if partner is None:
            raise BusinessError("바꿀 외주처를 골라 주세요.")
        if partner.kind not in ("outsource", "both"):
            raise BusinessError(f"{partner.name}은(는) 외주처로 등록되어 있지 않아요.")
        if partner.id == wo.partner_id:
            raise BusinessError("지금과 같은 외주처예요.")
        if not proc.outsourcable:
            raise BusinessError(f"{proc.name} 공정은 외주로 할 수 없어요.")
    elif not proc.inhouse_capable:
        raise BusinessError(f"{proc.name} 공정은 외주로만 할 수 있어요.")
    return os


def request_wo_outsource(
    db: Session,
    wo: WorkOrder,
    *,
    is_outsourced: bool,
    partner_id: int | None,
    reason: str | None = None,
) -> ChangeRequest:
    """생산관리: 외주로 나간 공정을 자체 생산으로 돌리거나 업체를 바꾸고, 자체 생산을 외주로
    돌린다(12/23) → 영업 승인 (12/18)."""
    _wo_check(db, wo, is_outsourced, partner_id)
    if not _reason(reason):
        raise BusinessError("바꾸는 사유를 넣어 주세요.")
    job = db.get(Job, wo.job_id)
    assert job is not None
    for cr in pending(db, order_id=job.order_id):
        if cr.kind == "wo_outsource" and (cr.payload or {}).get("work_order_id") == wo.id:
            raise BusinessError(
                "이미 승인 대기 중인 변경 요청이 있어요.",
                "기다리거나, 요청을 철회하고 다시 요청해 주세요.",
            )
    old = (f"외주 {wo.partner.name}" if wo.partner else "외주") if wo.is_outsourced else "자체 생산"
    new = "자체 생산"
    if is_outsourced:
        partner = db.get(Partner, partner_id)
        assert partner is not None
        new = f"외주 {partner.name}"
    cr = ChangeRequest(
        kind="wo_outsource",
        order_id=job.order_id,
        payload={
            "work_order_id": wo.id,
            "is_outsourced": is_outsourced,
            "partner_id": partner_id if is_outsourced else None,
        },
        summary=f"{wo.code} {wo.process.name}: {old} → {new}",
        reason=_reason(reason),
    )
    if setting.get(db, setting.ADJUST_SALES_APPROVAL):
        return _create(db, cr)
    return _apply_now(db, cr)


def _apply_now(db: Session, cr: ChangeRequest) -> ChangeRequest:
    """운영 설정 「생산 조정 영업 승인」을 끄면 (12/24): 생산관리가 바로 반영하고 영업에 알린다."""
    db.add(cr)
    db.flush()
    msgs = _apply(db, cr)
    cr.result = " / ".join(msgs)[:1000] or None
    _decide(db, cr, "approved", "영업 승인 없이 바로 반영 (운영 설정)")
    audit.record(
        db, "approve", "change_request", cr.id, summary=f"{KIND[cr.kind]} {cr.summary}"[:500]
    )
    me = current_actor().user_id
    ids = [u for u in deciders(db, cr) if u != me]
    if ids:
        notify.notify(
            db,
            "production.change_applied",
            f"생산관리가 바꿨어요 ({KIND[cr.kind]}): {cr.summary}",
            body=" / ".join(x for x in (cr.reason, cr.result) if x) or None,
            link=board_link(cr),
            entity="change_request",
            entity_id=cr.id,
            user_ids=ids,
        )
    return cr


def pending_wo(db: Session, job: Job) -> dict[int, ChangeRequest]:
    """Job 작업지시별 승인 대기 중인 외주 변경."""
    return {
        int(cr.payload["work_order_id"]): cr
        for cr in pending(db, order_id=job.order_id)
        if cr.kind == "wo_outsource"
    }


def _apply_wo_outsource(db: Session, v: dict[str, Any]) -> list[str]:
    from app.domain.mes import service as mes

    wo = db.get(WorkOrder, v["work_order_id"])
    if wo is None:
        raise BusinessError("작업지시를 찾을 수 없어요.")
    is_out, partner_id = bool(v["is_outsourced"]), v.get("partner_id")
    os = _wo_check(db, wo, is_out, partner_id)
    out: list[str] = []
    if is_out and not wo.is_outsourced:  # 자체 생산 → 외주: 작업계획에서 뺀다 (12/23)
        from app.domain.production import planning

        if planning.unplan_quiet(db, wo):
            out.append("작업계획에서 뺐어요")
    if os is not None:
        sent = os.status != "draft"
        os.status = "cancelled"
        audit.record(db, "cancel", "outsource_order", os.id, summary=f"{os.code} 외주 변경")
        if sent:
            notify.notify(
                db,
                "os.cancelled",
                f"외주 발주 취소 {os.code}",
                body="작업처가 바뀌어 이 발주를 취소해요.",
                link=f"/os/{os.id}",
                entity="outsource_order",
                entity_id=os.id,
                partner_ids=[os.partner_id],
            )
        out.append(f"외주 발주 {os.code} 취소" + (" (외주처에 알림)" if sent else ""))
    wo.is_outsourced, wo.partner_id = is_out, partner_id if is_out else None
    job = db.get(Job, wo.job_id)
    assert job is not None
    if wo.piece_lot_id is None:  # Split 전: Job 확정 라우팅도 같이
        for jr in job.routing:
            if jr.seq == wo.routing_seq:
                jr.is_outsourced, jr.partner_id = wo.is_outsourced, wo.partner_id
    db.flush()
    db.expire(wo, ["partner"])
    if wo.process_code == md_rules.PLATE_PROCESS:  # 외부 출력은 우리 판재를 쓰지 않는다 (12/31)
        from app.domain.material import service as material

        out += material.replan_plates(db, job)
    audit.record(
        db, "outsource_change", "work_order", wo.id,
        summary=f"{wo.code} {'외주 ' + wo.partner.name if wo.partner else '자체 생산'}",
    )  # fmt: skip
    if is_out:
        for new in mes.create_outsource_orders(db, job):
            out.append(f"새 외주 발주 {new.code} ({new.partner.name}, {OS_LABEL[new.status]})")
    else:
        out.append("자체 생산: 작업계획에서 편성해 주세요")
    return out


OS_LABEL = {"draft": "작성 — 단가 확인 후 보내기", "sent": "발주"}


# ---------------------------------------------------------------- 승인·반려·철회


def _open(cr: ChangeRequest) -> None:
    if cr.status != "pending":
        raise BusinessError(f"이미 {STATUS[cr.status]}된 요청이에요.")


def _decide(db: Session, cr: ChangeRequest, status: str, note: str | None) -> None:
    cr.status = status
    cr.decided_by = current_actor().user_id
    cr.decided_at = clock.now()
    cr.decision_note = _reason(note)
    db.flush()
    for hook in DECIDED_HOOKS:
        hook(db, cr)


def _tell_requester(db: Session, cr: ChangeRequest, title: str) -> None:
    if cr.created_by and cr.created_by != current_actor().user_id:
        notify.notify(
            db,
            "production.change_decided",
            title,
            body=cr.decision_note or cr.result,
            link=board_link(cr),  # 게시판 글에 결과가 남는다 (12/25)
            entity="change_request",
            entity_id=cr.id,
            user_ids=[cr.created_by],
        )


def _apply(db: Session, cr: ChangeRequest) -> list[str]:
    v = _load(cr.payload or {})
    if cr.kind == "wo_outsource":
        return _apply_wo_outsource(db, v)
    if cr.kind == "supplement":
        return _apply_supplement(db, cr, v)
    if cr.kind in COMPONENT_KINDS:
        return _apply_component(db, cr, v)
    if cr.kind == "cancel_order":
        o = db.get(SalesOrder, cr.order_id)
        if o is None:
            raise BusinessError("발주서를 찾을 수 없어요.")
        out = sales.cancel_order(db, o, cr.reason, approved=True)
        _tell_sales_lead(
            db, o, f"발주서 전체 취소 승인: {o.code} {o.customer.name}", " / ".join(out) or None
        )
        return out
    if cr.kind == "revision_swap":
        o = db.get(SalesOrder, cr.order_id)
        line = db.get(SalesOrderLine, cr.order_line_id)
        new = db.get(Item, v.get("item_id"))
        if o is None or line is None or new is None:
            raise BusinessError("발주서 라인이나 리비전을 찾을 수 없어요.")
        return sales.swap_line_revision(db, o, line, new)
    if cr.kind in ("qty", "due", "cancel_line"):
        o = db.get(SalesOrder, cr.order_id)
        line = db.get(SalesOrderLine, cr.order_line_id)
        if o is None or line is None:
            raise BusinessError("발주서 라인을 찾을 수 없어요.")
        if cr.kind == "qty":
            return sales.update_order_line(db, o, line, {"qty": v["qty"]}, approved=True)
        if cr.kind == "due":
            due = date.fromisoformat(v["due_date"])
            out = sales.update_order_line(db, o, line, {"due_date": due}, approved=True)
            return out + _job_due(db, line)
        return sales.cancel_order_line(db, o, line, approved=True)
    if cr.kind == "routing_add":
        item = db.get(Item, cr.item_id)
        if item is None:
            raise BusinessError("품목을 찾을 수 없어요.")
        md.add_routing_line(db, item, v)
        return []
    line = _routing_line(db, cr.routing_line_id)
    if cr.kind == "routing_update":
        md.update_routing_line(db, line, v)
    elif cr.kind == "routing_adjust":
        md.adjust_routing_line(db, line, v)
    else:
        md.delete_routing_line(db, line)
    return []


def request_supplement(
    db: Session,
    job: Job,
    line: SalesOrderLine,
    qty: Decimal,
    reason: str | None,
    due_date: date | None = None,
) -> ChangeRequest:
    """생산관리: 부족분 추가 생산(보충 Job) 요청 → 생산리더 승인 때 Job을 만든다 (12/18)."""
    from app.domain.production import supplement

    src = supplement.root_of(db, job)
    supplement.check(db, src, line, qty, reason or "")
    _no_dup_line(db, line.id, "supplement")
    return _create(
        db,
        ChangeRequest(
            kind="supplement",
            order_id=src.order_id,
            order_line_id=line.id,
            item_id=line.item_id,
            payload=_dump(
                {
                    "job_id": src.id,
                    "qty": qty,
                    "due_date": due_date.isoformat() if due_date else None,
                }
            ),
            summary=f"{src.code} {line.item.name} {_n(qty)}개 보충",
            reason=_reason(reason),
        ),
    )


def request_cancel_order(db: Session, o: SalesOrder, reason: str | None) -> ChangeRequest:
    """영업: 생산 확정한 발주서 전체 취소 요청 → 생산리더 승인 (12/18). 영향은 요청에 남기고
    생산리더(승인 화면)·영업리더(알림)에게 보인다."""
    if o.status != "confirmed":
        raise BusinessError("1차 확정한 발주서만 취소 요청을 해요.")
    if not _reason(reason):
        raise BusinessError("취소 사유를 넣어 주세요.")
    if blocks := sales.cancel_blocks(db, o):
        raise BusinessError(blocks[0])
    for cr in pending(db, order_id=o.id):
        if cr.kind == "cancel_order":
            raise BusinessError("이미 승인 대기 중인 발주서 취소 요청이 있어요.")
    impact = sales.cancel_impact(db, o)
    cr = _create(
        db,
        ChangeRequest(
            kind="cancel_order",
            order_id=o.id,
            payload={"impact": impact},
            summary=f"{o.code} {o.customer.name} 발주서 전체 취소",
            reason=_reason(reason),
        ),
    )
    _tell_sales_lead(
        db,
        o,
        f"발주서 전체 취소 요청: {o.code} {o.customer.name}",
        f"사유: {cr.reason}. 영향: " + (" / ".join(impact) or "없음"),
    )
    return cr


def _tell_sales_lead(db: Session, o: SalesOrder, title: str, body: str | None) -> None:
    _tell_lead(db, "order.cancel_info", title, body, f"/sales/orders/{o.id}", "sales_order", o.id)


def _tell_lead(
    db: Session, kind: str, title: str, body: str | None, link: str, entity: str, entity_id: int
) -> None:
    """영업리더에게 내용 알림 (승인은 생산리더, 12/18)."""
    me = current_actor().user_id
    ids = [u for u in users_with_role(db, "sales_lead") if u != me]
    if ids:
        notify.notify(
            db,
            kind,
            title,
            body=(body or "")[:1000] or None,
            link=link,
            entity=entity,
            entity_id=entity_id,
            user_ids=ids,
        )


# ------------------------------------------------ 구성품 추가·변경·삭제 (생산 중 품목, 12/18)


def _comp_desc(db: Session, v: dict[str, Any]) -> str:
    child = db.get(Item, v.get("child_item_id"))
    name = f"{child.code} {child.name}" if child else "구성품"
    return f"{name} {_n(Decimal(str(v.get('qty') or 0)))}개"


def _comp_dup(db: Session, item: Item, payload: dict[str, Any]) -> None:
    for cr in pending(db, item_id=item.id):
        if cr.kind not in COMPONENT_KINDS:
            continue
        p = cr.payload or {}
        same_comp = p.get("comp_id") is not None and p.get("comp_id") == payload.get("comp_id")
        same_child = (
            "child_item_id" in payload and p.get("child_item_id") == payload["child_item_id"]
        )
        if same_comp or same_child:
            raise BusinessError(
                "이미 승인 대기 중인 변경 요청이 있어요.",
                "기다리거나, 요청을 철회하고 다시 요청해 주세요.",
            )


def request_component(
    db: Session,
    item: Item,
    action: str,
    values: dict[str, Any] | None = None,
    comp: ProductComponent | None = None,
    reason: str | None = None,
) -> ChangeRequest:
    """영업: 생산 중 품목의 구성품 추가(add)·변경(update)·삭제(delete) → 생산리더 승인,
    영업리더 알림. 값은 요청 때 검사하고 승인 때 그 값으로 반영한다."""
    kind = f"component_{action}"
    if kind not in COMPONENT_KINDS:
        raise BusinessError("알 수 없는 구성품 변경이에요.")
    if not _reason(reason):
        raise BusinessError("변경 사유를 넣어 주세요.")
    if action == "add":
        payload = dict(values or {})
        md.check_component(db, item, payload, None)
        summary = f"{item.code} {item.name} 구성품 추가: {_comp_desc(db, payload)}"
    else:
        if comp is None or comp.parent_item_id != item.id:
            raise BusinessError("구성품 줄을 찾을 수 없어요.")
        old = md.component_values(comp)
        if action == "update":
            merged = old | dict(values or {})
            md.check_component(db, item, merged, comp.id)
            payload = {"comp_id": comp.id, "qty": merged["qty"], "supply": merged["supply"]}
            summary = (
                f"{item.code} {item.name} 구성품 변경: {_comp_desc(db, old)} → "
                f"{_n(Decimal(str(merged['qty'])))}개"
            )
            if merged["supply"] != old["supply"]:
                summary += f", 조달 {merged['supply']}"
        else:
            payload = {"comp_id": comp.id, "child_item_id": comp.child_item_id}
            summary = f"{item.code} {item.name} 구성품 삭제: {_comp_desc(db, old)}"
    _comp_dup(db, item, payload)
    cr = _create(
        db,
        ChangeRequest(
            kind=kind,
            item_id=item.id,
            payload=_dump(payload),
            summary=summary,
            reason=_reason(reason),
        ),
    )
    live = ", ".join(_live_orders(db, item.id)) or "-"
    _tell_lead(
        db, "item.component_info", f"구성품 변경 요청 (생산리더 승인): {summary}",
        f"사유: {cr.reason}. 생산 중 발주서: {live}",
        f"/masterdata/items/{item.id}?tab=components", "item", item.id,
    )  # fmt: skip
    return cr


def _live_orders(db: Session, item_id: int) -> list[str]:
    return sorted(
        set(
            db.scalars(
                select(SalesOrder.code)
                .join(SalesOrderLine, SalesOrderLine.order_id == SalesOrder.id)
                .where(
                    SalesOrderLine.item_id == item_id,
                    SalesOrderLine.released_at.is_not(None),
                    SalesOrderLine.status.notin_(_LINE_DONE),
                    SalesOrder.status == "confirmed",
                )
            )
        )
    )


def _apply_component(db: Session, cr: ChangeRequest, v: dict[str, Any]) -> list[str]:
    item = db.get(Item, cr.item_id)
    if item is None:
        raise BusinessError("품목을 찾을 수 없어요.")
    if cr.kind == "component_add":
        md.add_component(db, item, v)
    else:
        comp = db.get(ProductComponent, v.get("comp_id"))
        if comp is None or comp.parent_item_id != item.id:
            raise BusinessError("구성품 줄이 이미 없어요.")
        if cr.kind == "component_update":
            md.update_component(db, comp, {k: v[k] for k in ("qty", "supply") if k in v})
        else:
            md.delete_component(db, comp)
    db.flush()
    live = _live_orders(db, item.id)
    out = [f"생산 중 발주서 {', '.join(live)}: 발주서의 구성품 라인은 그대로예요"] if live else []
    _tell_lead(
        db, "item.component_info", f"구성품 변경 승인: {cr.summary}", " / ".join(out) or None,
        f"/masterdata/items/{item.id}?tab=components", "item", item.id,
    )  # fmt: skip
    return out


def pending_supplements(db: Session, job: Job) -> list[ChangeRequest]:
    return [
        cr
        for cr in pending(db, order_id=job.order_id)
        if cr.kind == "supplement" and (cr.payload or {}).get("job_id") == job.id
    ]


def _apply_supplement(db: Session, cr: ChangeRequest, v: dict[str, Any]) -> list[str]:
    from app.domain.production import supplement

    job = db.get(Job, int(v["job_id"]))
    line = db.get(SalesOrderLine, cr.order_line_id)
    if job is None or line is None:
        raise BusinessError("Job이나 발주서 라인을 찾을 수 없어요.")
    due = date.fromisoformat(v["due_date"]) if v.get("due_date") else None
    sup = supplement.create_supplement(db, job, line, v["qty"], cr.reason or "", due)
    return [f"보충 Job {sup.code} 투입 {sup.input_sheets:,}매"]


def _job_due(db: Session, line: SalesOrderLine) -> list[str]:
    """납기를 바꾼 라인이 든 Job의 납기 = 그 Job 라인 납기 중 가장 빠른 날."""
    out: list[str] = []
    jobs = db.scalars(
        select(Job).join(JobItem, JobItem.job_id == Job.id).where(JobItem.order_line_id == line.id)
    ).unique()
    for job in jobs:
        dues = [ji.order_line.due_date for ji in job.items if ji.order_line.due_date]
        new = min(dues) if dues else job.due_date
        if new != job.due_date:
            out.append(f"{job.code} 납기 {job.due_date} → {new}")
            job.due_date = new
    db.flush()
    return out


def approve(db: Session, cr: ChangeRequest, note: str | None = None) -> list[str]:
    """승인하면 바로 반영한다 (수량 → Job 투입 시트 재계산, 취소 → Job·발주 정리 훅)."""
    _open(cr)
    msgs = _apply(db, cr)
    cr.result = " / ".join(msgs)[:1000] or None
    _decide(db, cr, "approved", note)
    audit.record(
        db, "approve", "change_request", cr.id, summary=f"{KIND[cr.kind]} {cr.summary}"[:500]
    )
    _tell_requester(db, cr, f"변경 승인 ({KIND[cr.kind]}): {cr.summary}")
    return msgs


def reject(db: Session, cr: ChangeRequest, note: str) -> None:
    _open(cr)
    if not _reason(note):
        raise BusinessError("반려 사유를 넣어 주세요.")
    _decide(db, cr, "rejected", note)
    audit.record(
        db, "reject", "change_request", cr.id, summary=f"{KIND[cr.kind]} {cr.summary}"[:500]
    )
    _tell_requester(db, cr, f"변경 반려 ({KIND[cr.kind]}): {cr.summary}")


def withdraw(db: Session, cr: ChangeRequest) -> None:
    """요청한 사람이 거둔다."""
    _open(cr)
    me = current_actor().user_id
    if cr.created_by is not None and me is not None and cr.created_by != me:
        raise BusinessError("요청한 사람만 철회할 수 있어요.")
    _decide(db, cr, "withdrawn", None)
    audit.record(db, "withdraw", "change_request", cr.id, summary=cr.summary[:500])
