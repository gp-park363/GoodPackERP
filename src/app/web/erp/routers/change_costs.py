"""변경 비용 월별 (변경 검토 3.6): 고객 청구·영업비·손실 처리 금액을 달마다 모아 본다."""

from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import select

from app.core import clock
from app.core.auth.service import AuthInfo
from app.domain.sales import permissions as perm
from app.domain.sales import sheet_change
from app.domain.sales.models import SalesOrder
from app.web.erp.routers.masters import require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/sales/change-costs")


@router.get("")
def change_costs(
    request: Request, db: DB, month: str | None = None, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.VIEW)
    try:
        m = date.fromisoformat(f"{month}-01") if month else clock.today().replace(day=1)
    except ValueError:
        m = clock.today().replace(day=1)
    sums, rows = sheet_change.month_costs(db, m)
    ids = {r.order_id for r in rows}
    orders = {o.id: o for o in db.scalars(select(SalesOrder).where(SalesOrder.id.in_(ids)))}
    ctx: dict[str, Any] = {
        "page_title": "변경 비용",
        "month": f"{m:%Y-%m}",
        "sums": sums,
        "total": sum(sums.values()),
        "rows": rows,
        "orders": orders,
        "kinds": sheet_change.COST_KIND,
    }
    return render(templates, request, "sales/change_costs.html", ctx)
