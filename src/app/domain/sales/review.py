"""디자인 검토 (변경 검토 3.5): 만들 수 있는지 사내에서 미리 확인 (고객 컨펌과 다름).

영업이 고객 발주 라인에서 요청 → 디자인 검토 목록·알림 → 디자인부가 가능/조건부 가능/불가 회신
→ 요청한 영업에 알림. 검토 중이어도 견적 제출·고객 발주 1차 확정은 된다 (표시만).
"불가"는 디자인이 확정되지 않으므로 생산 확정으로 내려가지 않는다 (막지 않고 표시만).
견적에서는 따로 요청하지 않고 디자인 의뢰(요청 사항·접수·보완 요청)에서 함께 본다 (12/15).
예전에 견적에서 한 검토는 고객 발주 전환 때 고객 발주 라인으로 이어진다.
"""

from datetime import date

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core import audit, clock, notify
from app.core.auth.service import users_with_permission
from app.core.context import current_actor
from app.core.errors import BusinessError
from app.domain.sales import permissions as perm
from app.domain.sales.models import DesignReview, QuoteLine, QuoteTier, SalesOrderLine

RESULT = {"ok": "가능", "conditional": "조건부 가능", "no": "불가"}
STATUS = {"requested": "검토 중", "answered": "회신", "cancelled": "취소"}


def request(
    db: Session,
    *,
    quote_line: QuoteLine | None = None,
    order_line: SalesOrderLine | None = None,
    text: str,
    reply_by: date | None = None,
) -> DesignReview:
    """검토 요청. 열린 요청이 있으면 막는다 (다시 체크 = 회신 뒤 재검토)."""
    if quote_line is not None:  # 12/15: 견적에서는 디자인 의뢰에서 함께 본다
        raise BusinessError(
            "견적에서는 디자인 검토를 따로 요청하지 않아요.",
            "디자인 의뢰의 요청 사항에 적어 주세요.",
        )
    if order_line is None:
        raise BusinessError("고객 발주 라인에서 요청해요.")
    text = (text or "").strip()
    if not text:
        raise BusinessError(
            "검토 요청 내용을 넣어 주세요.", "예: 업체 데이터로 별색 2도 인쇄가 되는지"
        )
    line = quote_line or order_line
    assert line is not None
    current = latest(db, quote_line=quote_line, order_line=order_line)
    if current is not None and current.status == "requested":
        raise BusinessError("이미 검토 중이에요.", "회신을 받은 뒤 다시 요청해 주세요.")
    rv = DesignReview(
        item_id=line.item_id,
        quote_line_id=quote_line.id if quote_line else _quote_line_id(db, order_line),
        order_line_id=order_line.id if order_line else None,
        request=text,
        reply_by=reply_by,
        requested_by=current_actor().user_id,
        status="requested",
    )
    db.add(rv)
    db.flush()
    ids = users_with_permission(db, perm.DESIGN_REVIEW)
    if ids:
        notify.notify(
            db,
            "design.review",
            f"디자인 검토 요청: {rv.item.code} {rv.item.name}",
            body=text + (f" (회신 희망 {reply_by:%m/%d})" if reply_by else ""),
            link="/sales/requests#reviews",
            entity="design_review",
            entity_id=rv.id,
            user_ids=ids,
        )
    audit.record(db, "request", "design_review", rv.id, summary=f"{rv.item.code} {text}")
    return rv


def answer(db: Session, rv: DesignReview, result: str, opinion: str | None) -> DesignReview:
    if rv.status != "requested":
        raise BusinessError("검토 중인 요청에만 회신해요.")
    if result not in RESULT:
        raise BusinessError("검토 결과는 가능·조건부 가능·불가 중 하나예요.")
    opinion = (opinion or "").strip() or None
    if result != "ok" and not opinion:
        raise BusinessError("조건부 가능·불가는 의견을 넣어 주세요 (고칠 사양 등).")
    rv.status, rv.result, rv.opinion = "answered", result, opinion
    rv.answered_at, rv.answered_by = clock.now(), current_actor().user_id
    db.flush()
    if rv.requested_by:
        notify.notify(
            db,
            "design.review_answered",
            f"디자인 검토 {RESULT[result]}: {rv.item.code} {rv.item.name}",
            body=opinion or "그대로 진행해요.",
            link=_link(db, rv),
            entity="design_review",
            entity_id=rv.id,
            user_ids=[rv.requested_by],
        )
    audit.record(
        db,
        "answer",
        "design_review",
        rv.id,
        summary=f"{rv.item.code} {RESULT[result]} {opinion or ''}",
    )
    return rv


def cancel(db: Session, rv: DesignReview) -> None:
    if rv.status != "requested":
        raise BusinessError("검토 중인 요청만 취소해요.")
    rv.status = "cancelled"
    audit.record(db, "cancel", "design_review", rv.id, summary=rv.item.code)


def _quote_line_id(db: Session, ln: SalesOrderLine | None) -> int | None:
    if ln is None or ln.quote_tier_id is None:
        return None
    tier = db.get(QuoteTier, ln.quote_tier_id)
    return tier.line_id if tier else None


def _link(db: Session, rv: DesignReview) -> str:
    if rv.order_line_id:
        ln = db.get(SalesOrderLine, rv.order_line_id)
        if ln is not None:
            return f"/sales/orders/{ln.order_id}"
    if rv.quote_line_id:
        ql = db.get(QuoteLine, rv.quote_line_id)
        if ql is not None:
            return f"/sales/quotes/{ql.quote_id}"
    return "/sales/requests"


def latest(
    db: Session, *, quote_line: QuoteLine | None = None, order_line: SalesOrderLine | None = None
) -> DesignReview | None:
    """라인의 현재 검토 (가장 최근 요청). 고객 발주 라인은 견적에서 이어 온 검토도 본다."""
    conds = []
    if quote_line is not None:
        conds.append(DesignReview.quote_line_id == quote_line.id)
    if order_line is not None:
        conds.append(DesignReview.order_line_id == order_line.id)
        if (qid := _quote_line_id(db, order_line)) is not None:
            conds.append(DesignReview.quote_line_id == qid)
    if not conds:
        return None
    return db.scalar(
        select(DesignReview)
        .where(or_(*conds), DesignReview.status != "cancelled")
        .order_by(DesignReview.id.desc())
        .limit(1)
    )


def carry_to_order(db: Session, quote_line: QuoteLine, order_line: SalesOrderLine) -> None:
    """견적에서 한 검토는 고객 발주로 이어진다 (다시 체크하지 않아도 된다)."""
    for rv in db.scalars(
        select(DesignReview).where(
            DesignReview.quote_line_id == quote_line.id, DesignReview.order_line_id.is_(None)
        )
    ):
        rv.order_line_id = order_line.id


def tag(rv: DesignReview | None) -> str | None:
    """라인 표시: 'review'(디자인 검토 중) / 'review_no'(검토 불가) / 'review_cond'(조건부)."""
    if rv is None:
        return None
    if rv.status == "requested":
        return "review"
    if rv.result == "no":
        return "review_no"
    if rv.result == "conditional":
        return "review_cond"
    return None


def queue(db: Session, *, include_done: bool = False, limit: int = 200) -> list[DesignReview]:
    """디자인 검토 목록: 검토 중 먼저 (회신 희망일 순), 회신한 것은 최근 것."""
    q = select(DesignReview).where(DesignReview.status != "cancelled")
    if not include_done:
        q = q.where(DesignReview.status == "requested")
    q = q.order_by(
        (DesignReview.status != "requested"),
        DesignReview.reply_by.nulls_last(),
        DesignReview.id.desc(),
    )
    return list(db.scalars(q.limit(limit)))


def _register() -> None:
    from app.domain.sales import service as svc

    if carry_to_order not in svc.QUOTE_LINE_CONVERTED_HOOKS:
        svc.QUOTE_LINE_CONVERTED_HOOKS.append(carry_to_order)


_register()
