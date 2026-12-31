"""견적 화면: 목록 · 견적 차수 비교 · 고객용 견적서 · 상태 바꾸기.

12/29 흐름 개편 2단계: 견적 등록·견적 시트(박스·안·확정)는 quote_sheet 라우터에 있다.
옛 견적 단계 화면(① 고객 → ② 판·제품 → ③ 계산 → ④ 의뢰 → ⑤ 발주서)과 견적 판은 2-3에서 없앴다.
"""

from decimal import Decimal

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core import setting
from app.core.auth.models import AppUser
from app.core.auth.permissions import DATA_PRICE
from app.core.auth.service import AuthInfo, ForbiddenError
from app.core.errors import NotFoundError
from app.domain.masterdata.models import Customer, Item
from app.domain.sales import permissions as perm
from app.domain.sales import prep, rules
from app.domain.sales import quote_sheet as qs
from app.domain.sales import service as svc
from app.domain.sales.models import Quote, QuoteBox, QuoteOption, QuoteOptionBox, QuoteOptionTier
from app.web.erp.routers.masters import flash_redirect, require_perm
from app.web.erp.templating import templates
from app.web.erp.ui import FRAME_HEADER
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/sales/quotes")

PAGE = 50


def _quote(db: Session, quote_id: int) -> Quote:
    q = db.get(Quote, quote_id)
    if q is None:
        raise NotFoundError("견적을 찾을 수 없어요.")
    return q


def author(db: Session, q: Quote) -> str:
    who = db.get(AppUser, q.created_by) if q.created_by else None
    return who.name if who else ""


def can_work(q: Quote, auth: AuthInfo) -> bool:
    """견적을 고치고 처리하는 사람: 작성자와 영업리더 (12/31)."""
    return svc.can_work_quote(q, auth.user_id, auth.can(perm.QUOTE_EDIT), auth.can(perm.QUOTE_LEAD))


def require_work(db: Session, q: Quote, auth: AuthInfo) -> None:
    if not can_work(q, auth):
        who = author(db, q)
        raise ForbiddenError(f"작성자{' ' + who if who else ''}와 영업리더만 처리할 수 있어요.")


@router.get("")
def list_quotes(
    request: Request,
    db: DB,
    q: str | None = None,
    status: str | None = None,
    page: int = 1,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.VIEW)
    stmt = select(Quote).join(Customer)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                Quote.code.ilike(like),
                Customer.name.ilike(like),
                Customer.code.ilike(like),
                Quote.boxes.any(QuoteBox.item.has(Item.name.ilike(like))),
            )
        )
    if status in rules.QUOTE_STATUS:
        stmt = stmt.where(Quote.status == status)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    pages = max((total + PAGE - 1) // PAGE, 1)
    page = min(max(page, 1), pages)
    stmt = stmt.order_by(Quote.id.desc()).limit(PAGE).offset((page - 1) * PAGE)
    quotes = db.scalars(stmt).unique().all()
    return render(
        templates,
        request,
        "sales/quotes/list.html",
        {
            "page_title": "견적",
            "quotes": quotes,
            "q": q or "",
            "status": status or "",
            "total": total,
            "page": page,
            "pages": pages,
            "rules": rules,
            "can_edit": auth.can(perm.QUOTE_EDIT),
            "can_price": auth.can(DATA_PRICE),
            "amounts": {x.id: _quote_amount(x) for x in quotes},
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


def _quote_amount(q: Quote) -> Decimal | None:
    """목록 표시: 확정한 견적은 확정 금액 합, 아니면 비움 (안·수량 구간이 여럿이라)."""
    rows = qs.confirmed_boxes(q) if q.status in ("confirmed", "won") else []
    amounts = [
        ob.confirmed_qty * ob.confirmed_price
        for _, ob in rows
        if ob.confirmed_qty is not None and ob.confirmed_price is not None
    ]
    return sum(amounts, Decimal(0)) if amounts else None


@router.get("/{quote_id}/versions/{ver_no}")
def version_compare(
    request: Request,
    quote_id: int,
    ver_no: int,
    db: DB,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.VIEW, perm.DESIGN_VIEW)  # 상세는 디자인 조회로도 (링크)
    require_perm(auth, DATA_PRICE)  # 고객에게 내는 단가
    q = _quote(db, quote_id)
    v = next((x for x in svc.quote_versions(db, q.id) if x.ver_no == ver_no), None)
    if v is None:
        raise NotFoundError("견적 차수를 찾을 수 없어요.")
    return render(
        templates,
        request,
        "sales/quotes/version.html",
        {
            "page_title": f"{q.code} {ver_no}차 비교",
            "q": q,
            "v": v,
            "rows": svc.compare_version(db, q, v),
        },
    )


@router.get("/{quote_id}/document")
def document(
    request: Request, quote_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """고객용 견적서 (v1.4 3.12): 제품 단가 하나 (인서트·패드·판비 포함). 내역은 사내 화면만."""
    require_perm(auth, perm.VIEW, perm.DESIGN_VIEW)  # 상세는 디자인 조회로도 (링크)
    require_perm(auth, DATA_PRICE)  # 고객에게 내는 단가
    q = _quote(db, quote_id)

    def bundle(o: QuoteOption, ob: QuoteOptionBox, t: QuoteOptionTier | None = None) -> qs.Bundle:
        return qs.bundle(db, q, o, ob, t)

    return templates.TemplateResponse(
        request,
        "sales/quotes/document.html",
        {
            "q": q,
            "qs": qs,
            "bundle": bundle,
            "pad_info": qs.pad_info,
            "tier_price": svc.tier_price,
            "rules": rules,
            "company": setting.company(db),
            # 디자인 확정 전 품목이 있으면 단서 문구 (12/16)
            "print_unsettled": svc.print_unsettled(db, q),
            "prep": prep,
            "prep_labels": prep.labels(db),
            # 오른쪽 패널로 미리 본다 (12/26): 틀 없이 본문만
            "in_panel": request.headers.get(FRAME_HEADER) == "panel",
        },
    )


@router.post("/{quote_id}/{action}")
def transition(
    quote_id: int,
    action: str,
    db: DB,
    reason: str | None = Form(None),
    lost_kind: str | None = Form(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    q = _quote(db, quote_id)
    require_work(db, q, auth)
    svc.transition_quote(db, q, action, reason, lost_kind=lost_kind)
    return flash_redirect(f"/sales/quotes/{quote_id}", action)
