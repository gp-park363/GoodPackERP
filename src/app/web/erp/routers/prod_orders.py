"""생산 › 생산 오더 (12/31, 4-2): 영업이 발주서를 확정하면 생산 오더가 이 목록에 「확인 대기」로
온다. 생산관리가 판·원지·공정 검증 결과와 디자인·목형·원지 진행을 보고 발주서 하나씩 [확인]하면
Job·작업 계획·작업지시·외주 초안·자재 소요가 만들어진다 (release.run). 반려는 없다."""

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import select

from app.core.auth.service import AuthInfo
from app.core.errors import NotFoundError
from app.domain.production import permissions as perm
from app.domain.sales import order_tasks, release
from app.domain.sales import service as svc
from app.domain.sales.models import SalesOrder, SalesOrderLine
from app.web.erp.routers.masters import flash_redirect, require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/production/orders")


def waiting(db: DB) -> list[SalesOrder]:
    """확인 대기: 확정한 발주서 중 생산 확정 전 줄이 남은 것 (납기 빠른 순)."""
    orders = db.scalars(
        select(SalesOrder)
        .where(
            SalesOrder.status == "confirmed",
            SalesOrder.id.in_(
                select(SalesOrderLine.order_id).where(
                    SalesOrderLine.status == "confirmed", SalesOrderLine.released_at.is_(None)
                )
            ),
        )
        .order_by(SalesOrder.due_date.nulls_last(), SalesOrder.id)
    ).all()
    return [o for o in orders if release.units(o)]  # 구매해서 파는 완제품만 남은 발주서는 뺀다


def _row(db: DB, o: SalesOrder) -> dict[str, Any]:
    lines = [ln for unit in release.units(o) for ln in unit]
    return {
        "o": o,
        "lines": [ln for ln in lines if ln.parent_line_id is None],
        "tasks": [t for t in order_tasks.tasks(db, o) if t.key != "production"],
        "chk": svc.check_order(db, o, lines),
        "hold": [w for unit in release.units(o) for w in release.waiting_reasons(o, unit)],
    }


@router.get("")
def order_list(request: Request, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    require_perm(auth, perm.JOB_VIEW)
    rows = [_row(db, o) for o in waiting(db)]
    ctx: dict[str, Any] = {
        "page_title": "생산 오더",
        "rows": rows,
        "can_confirm": auth.can(perm.PLAN_EDIT),
    }
    return render(templates, request, "production/orders.html", ctx)


@router.post("/{order_id}/confirm")
def order_confirm(order_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    """생산 확인: 이 발주서의 생산 확정 전 줄을 검증해 통과한 판 단위로 Job을 만든다."""
    require_perm(auth, perm.PLAN_EDIT)
    o = db.get(SalesOrder, order_id)
    if o is None:
        raise NotFoundError("발주서를 찾을 수 없어요.")
    r = release.run(db, order=o)
    if r.released:
        msg = "prod_order_released" if not r.failed else "prod_order_partial"
    else:
        msg = "prod_order_failed" if r.failed else "prod_order_none"
    return flash_redirect("/production/orders", msg)
