"""디자인 검토 (변경 검토 3.5): 회신(디자인부), 고객 발주 라인에서 요청(영업).

12/17 목록은 디자인 의뢰 화면에 합쳤다 (review_context). 예전 주소는 그리로 보낸다."""

from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Form
from fastapi.responses import RedirectResponse, Response

from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.domain.sales import permissions as perm
from app.domain.sales import review
from app.domain.sales.models import DesignReview, QuoteLine, SalesOrderLine
from app.web.erp.routers.masters import flash_redirect, require_perm
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB

router = APIRouter(prefix="/sales/design-reviews")


def _review(db: DB, review_id: int) -> DesignReview:
    rv = db.get(DesignReview, review_id)
    if rv is None:
        raise NotFoundError("디자인 검토를 찾을 수 없어요.")
    return rv


def review_context(db: DB, auth: AuthInfo, view: str) -> dict[str, Any]:
    """디자인 의뢰 화면의 '디자인 검토' 칸 (12/17 합침)."""
    reviews = review.queue(db, include_done=view == "all")
    return {
        "reviews": reviews,
        "review_view": view,
        "review_results": review.RESULT,
        "review_statuses": review.STATUS,
        "review_links": {rv.id: review._link(db, rv) for rv in reviews},
        "can_answer": auth.can(perm.DESIGN_REVIEW),
    }


@router.get("")
def review_list(view: str = "open", auth: AuthInfo = Depends(current_auth)) -> Response:
    require_perm(auth, perm.DESIGN_VIEW)
    q = "?reviews=all" if view == "all" else ""
    return RedirectResponse(f"/sales/requests{q}#reviews", status_code=303)


@router.post("/request")
def request_review(
    db: DB,
    text: str = Form(""),
    reply_by: str | None = Form(None),
    quote_line: int | None = Form(None),
    order_line: int | None = Form(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """고객 발주 라인에서 디자인 검토 요청 (영업). 견적은 디자인 의뢰에서 본다."""
    try:
        due = date.fromisoformat(reply_by) if reply_by else None
    except ValueError as e:
        raise BusinessError("회신 희망일을 확인해 주세요.") from e
    if quote_line is not None:  # 12/15: 견적에서는 디자인 의뢰에서 함께 본다
        review.request(db, quote_line=db.get(QuoteLine, quote_line), text=text, reply_by=due)
    require_perm(auth, perm.ORDER_EDIT)
    ol = db.get(SalesOrderLine, order_line) if order_line is not None else None
    if ol is None:
        raise NotFoundError("고객 발주 라인을 찾을 수 없어요.")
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
    return flash_redirect("/sales/requests", "review_answered")


@router.post("/{review_id}/cancel")
def cancel_review(review_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    if not (auth.can(perm.QUOTE_EDIT) or auth.can(perm.ORDER_EDIT)):
        require_perm(auth, perm.ORDER_EDIT)
    rv = _review(db, review_id)
    review.cancel(db, rv)
    return flash_redirect(review._link(db, rv), "cancelled")
