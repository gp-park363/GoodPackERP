"""생산 확정 뒤 변경 요청·승인 (12/18 프로세스 잠금).

생산으로 넘어간 뒤에는 영업이 바로 바꾸지 않고 요청한다. 생산관리 중 권한자(추가 역할
production_change)가 Job·발주를 보고 승인하면 그때 반영하고, 반려하면 사유를 남긴다.

- 수량 변경·라인 취소: 생산 확정한 수주 라인 (sales.released)
- 공정 추가·변경·삭제: 생산 확정했고 아직 생산이 끝나지 않은 라인이 있는 품목
  (생산의 공정 조정 = 사내/외주·외주처·세부 공정·순서는 그대로 바로, 영업 알림)
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit, clock, notify
from app.core.auth.service import users_with_permission
from app.core.context import current_actor
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item, Partner, Process, ProcessDetail, RoutingLine
from app.domain.production import permissions as perm
from app.domain.production.models import ChangeRequest
from app.domain.sales import service as sales
from app.domain.sales.models import SalesOrder, SalesOrderLine

KIND = {
    "qty": "수량 변경",
    "cancel_line": "라인 취소",
    "routing_add": "공정 추가",
    "routing_update": "공정 변경",
    "routing_delete": "공정 삭제",
}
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
    """이 품목이 생산 중이면 (생산 확정했고 끝나지 않은 수주 라인) 공정 변경은 승인을 거친다."""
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
    db: Session, *, order_id: int | None = None, item_id: int | None = None
) -> list[ChangeRequest]:
    q = select(ChangeRequest).where(ChangeRequest.status == "pending")
    if order_id is not None:
        q = q.where(ChangeRequest.order_id == order_id)
    if item_id is not None:
        q = q.where(ChangeRequest.item_id == item_id)
    return list(db.scalars(q.order_by(ChangeRequest.id)))


def for_order(db: Session, order_id: int, limit: int = 20) -> list[ChangeRequest]:
    """수주 화면: 이 수주의 변경 요청 (대기 먼저, 최근 것부터)."""
    rows = db.scalars(
        select(ChangeRequest)
        .where(ChangeRequest.order_id == order_id)
        .order_by(ChangeRequest.id.desc())
        .limit(limit)
    )
    return sorted(rows, key=lambda r: r.status != "pending")


def for_item(db: Session, item_id: int, limit: int = 20) -> list[ChangeRequest]:
    rows = db.scalars(
        select(ChangeRequest)
        .where(ChangeRequest.item_id == item_id, ChangeRequest.kind.like("routing_%"))
        .order_by(ChangeRequest.id.desc())
        .limit(limit)
    )
    return sorted(rows, key=lambda r: r.status != "pending")


def listing(db: Session, status: str | None = "pending", limit: int = 200) -> list[ChangeRequest]:
    q = select(ChangeRequest)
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


def _create(db: Session, cr: ChangeRequest) -> ChangeRequest:
    db.add(cr)
    db.flush()
    me = current_actor().user_id
    ids = [u for u in users_with_permission(db, perm.CHANGE_APPROVE, explicit=True) if u != me]
    if ids:
        notify.notify(
            db,
            "production.change_request",
            f"변경 승인 요청 ({KIND[cr.kind]}): {cr.summary}",
            body=cr.reason,
            link="/production/changes",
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
    _no_dup(db, order_line_id=line.id)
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


def request_cancel(
    db: Session, o: SalesOrder, line: SalesOrderLine, reason: str | None = None
) -> ChangeRequest:
    if line.demand_kind == "bom":
        raise BusinessError("구성품 라인은 상위 라인을 취소하면 같이 취소돼요.")
    if not sales.released(o, line) or line.status == "cancelled":
        raise BusinessError("생산 확정한 라인만 취소를 요청해요. 그 전이면 바로 취소해요.")
    _no_dup(db, order_line_id=line.id)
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


def request_routing_add(
    db: Session, item: Item, values: dict[str, Any], reason: str | None = None
) -> ChangeRequest:
    values = md.prepare_routing_line(db, item, dict(values))
    return _create(
        db,
        ChangeRequest(
            kind="routing_add",
            item_id=item.id,
            payload=_dump(values),
            summary=f"{item.code} {item.name} 공정 추가: {_routing_desc(db, values)}",
            reason=_reason(reason),
        ),
    )


def _routing_line(db: Session, line_id: int | None) -> RoutingLine:
    line = db.get(RoutingLine, line_id) if line_id else None
    if line is None:
        raise BusinessError("공정 줄이 이미 없어요.", "공정 탭을 새로 열어 확인해 주세요.")
    return line


def request_routing_update(
    db: Session, line: RoutingLine, values: dict[str, Any], reason: str | None = None
) -> ChangeRequest:
    md.check_routing_update(db, line, dict(values))
    _no_dup(db, routing_line_id=line.id)
    item = db.get(Item, line.item_id)
    assert item is not None
    after = {k: getattr(line, k) for k in ("seq", "process_code", "process_detail_id")}
    after |= {"is_outsourced": line.is_outsourced, "partner_id": line.partner_id} | values
    return _create(
        db,
        ChangeRequest(
            kind="routing_update",
            item_id=item.id,
            routing_line_id=line.id,
            payload=_dump(values),
            summary=(
                f"{item.code} {item.name} 공정 변경: {md.routing_label(line)}"
                f" → {_routing_desc(db, after)}"
            ),
            reason=_reason(reason),
        ),
    )


def request_routing_delete(
    db: Session, line: RoutingLine, reason: str | None = None
) -> ChangeRequest:
    _no_dup(db, routing_line_id=line.id)
    item = db.get(Item, line.item_id)
    assert item is not None
    return _create(
        db,
        ChangeRequest(
            kind="routing_delete",
            item_id=item.id,
            routing_line_id=line.id,
            payload={},
            summary=f"{item.code} {item.name} 공정 삭제: {md.routing_label(line)}",
            reason=_reason(reason),
        ),
    )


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


def _tell_requester(db: Session, cr: ChangeRequest, title: str) -> None:
    if cr.created_by and cr.created_by != current_actor().user_id:
        link = (
            f"/sales/orders/{cr.order_id}"
            if cr.order_id
            else f"/masterdata/items/{cr.item_id}?tab=routing"
        )
        notify.notify(
            db,
            "production.change_decided",
            title,
            body=cr.decision_note or cr.result,
            link=link,
            entity="change_request",
            entity_id=cr.id,
            user_ids=[cr.created_by],
        )


def _apply(db: Session, cr: ChangeRequest) -> list[str]:
    v = _load(cr.payload or {})
    if cr.kind in ("qty", "cancel_line"):
        o = db.get(SalesOrder, cr.order_id)
        line = db.get(SalesOrderLine, cr.order_line_id)
        if o is None or line is None:
            raise BusinessError("수주 라인을 찾을 수 없어요.")
        if cr.kind == "qty":
            return sales.update_order_line(db, o, line, {"qty": v["qty"]}, approved=True)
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
    else:
        md.delete_routing_line(db, line)
    return []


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
