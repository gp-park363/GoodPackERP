"""영업 › 견적품 (12/15, 12/29 견적 박스): 견적에서 만든 임시 코드 제품 목록.
고객 발주 1차 확정 때 정식 코드가 붙는다.

기준정보 품목 목록에는 견적품이 나오지 않는다 (확정 전 임시 품목이라 영업에서 본다).
"""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import func, or_, select

from app.core.auth.service import AuthInfo
from app.domain.masterdata.models import Customer, Item
from app.domain.sales import permissions as perm
from app.domain.sales import rules
from app.domain.sales.models import Quote, QuoteBox
from app.web.erp.routers.masters import require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/sales/quote-items")
PAGE_SIZE = 50


@router.get("")
def list_quote_items(
    request: Request,
    db: DB,
    q: str | None = None,
    page: int = 1,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.VIEW)
    stmt = select(Item).where(Item.status == "quote")
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                Item.name.ilike(like),
                Item.code.ilike(like),
                Item.customer_id.in_(select(Customer.id).where(Customer.name.ilike(like))),
            )
        )
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    page = max(page, 1)
    items = db.scalars(
        stmt.order_by(Item.id.desc()).limit(PAGE_SIZE).offset((page - 1) * PAGE_SIZE)
    ).all()
    quotes: dict[int, list[Quote]] = {}
    if items:
        rows = db.execute(
            select(QuoteBox.item_id, Quote)
            .join(Quote, Quote.id == QuoteBox.quote_id)
            .where(QuoteBox.item_id.in_([it.id for it in items]))
            .order_by(Quote.id)
        ).all()
        for item_id, quote in rows:
            quotes.setdefault(item_id, []).append(quote)
    origin_ids = {it.revision_of_id for it in items if it.revision_of_id}
    origins = {o.id: o for o in db.scalars(select(Item).where(Item.id.in_(origin_ids)))}
    return render(
        templates,
        request,
        "sales/quote_items.html",
        {
            "page_title": "견적품",
            "items": items,
            "quotes": quotes,
            "origins": origins,
            "q": q or "",
            "page": page,
            "pages": max((total + PAGE_SIZE - 1) // PAGE_SIZE, 1),
            "total": total,
            "quote_status": rules.QUOTE_STATUS,
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )
