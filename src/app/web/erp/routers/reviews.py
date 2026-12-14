"""디자인 검토 화면 (변경 검토 3.5): 목록·회신(디자인부), 견적·수주 라인에서 요청(영업)."""

from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import Response

from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.domain.sales import permissions as perm
from app.domain.sales import review
from app.domain.sales.models import DesignReview, QuoteLine, SalesOrderLine
from app.web.erp.routers.masters import flash_redirect, require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/sales/design-reviews")


def _review(db: DB, review_id: int) -> DesignReview:
    rv = db.get(DesignReview, review_id)
    if rv is None:
        raise NotFoundError("디자인 검토를 찾을 수 없어요.")
    return rv


@router.get("")
def review_list(
    request: Request, db: DB, view: str = "open", auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.VIEW)
    ctx: dict[str, Any] = {
        "page_title": "디자인 검토",
        "reviews": review.queue(db, include_done=view == "all"),
        "view": view,
        "results": review.RESULT,
        "statuses": review.STATUS,
        "links": {rv.id: review._link(db, rv) for rv in review.queue(db, include_done=True)},
        "can_answer": auth.can(perm.DESIGN_REVIEW),
    }
    return render(templates, request, "sales/reviews/list.html", ctx)


@router.post("/request")
def request_review(
    db: DB,
    text: str = Form(""),
    reply_by: str | None = Form(None),
    quote_line: int | None = Form(None),
    order_line: int | None = Form(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """견적·수주 라인에서 디자인 검토 요청 (영업)."""
    try:
        due = date.fromisoformat(reply_by) if reply_by else None
    except ValueError as e:
        raise BusinessError("회신 희망일을 확인해 주세요.") from e
    if quote_line is not None:
        require_perm(auth, perm.QUOTE_EDIT)
        ql = db.get(QuoteLine, quote_line)
        if ql is None:
            raise NotFoundError("견적 라인을 찾을 수 없어요.")
        review.request(db, quote_line=ql, text=text, reply_by=due)
        return flash_redirect(f"/sales/quotes/{ql.quote_id}", "review_requested")
    require_perm(auth, perm.ORDER_EDIT)
    ol = db.get(SalesOrderLine, order_line) if order_line is not None else None
    if ol is None:
        raise NotFoundError("수주 라인을 찾을 수 없어요.")
    review.request(db, order_line=ol, text=text, reply_by=due)
    return flash_redirect(f"/sales/orders/{ol.order_id}", "review_requested")


@router.post("/{review_id}/answer")
def answer_review(
    review_id: int,
    db: DB,
    result: str = Form(""),
    opinion: str | None = Form(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.DESIGN_REVIEW)
    review.answer(db, _review(db, review_id), result, opinion)
    return flash_redirect("/sales/design-reviews", "review_answered")


@router.post("/{review_id}/cancel")
def cancel_review(review_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    if not (auth.can(perm.QUOTE_EDIT) or auth.can(perm.ORDER_EDIT)):
        require_perm(auth, perm.ORDER_EDIT)
    rv = _review(db, review_id)
    review.cancel(db, rv)
    return flash_redirect(review._link(db, rv), "cancelled")
