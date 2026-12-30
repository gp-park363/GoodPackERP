"""영업 › 발주서로 만든 일 현황 (12/30 메뉴 정리): 디자인 의뢰 · 목형 의뢰 · 생산 오더.
원지·원단은 원지·원단 발주 화면 위에 같은 표로 (rows_of).
확정한 발주서마다 그 일의 상태와 링크를 본다 (발주서 상세 「할 일」 카드와 같은 것).
기본은 진행 중(끝나지 않은 것)만, 「전체」는 최근 확정 순 200건."""

from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import select

from app.core.auth.service import AuthInfo
from app.core.errors import NotFoundError
from app.domain.sales import order_tasks
from app.domain.sales import permissions as perm
from app.domain.sales.models import SalesOrder
from app.web.erp.routers.masters import require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/sales/order-status")


@dataclass(frozen=True)
class Kind:
    title: str
    desc: str


KINDS = {
    "design": Kind("디자인 의뢰 현황", "발주서를 확정할 때 디자인실에 보낸 디자인 의뢰예요."),
    "die": Kind("목형 의뢰 현황", "발주서를 확정할 때 목형실에 보낸 목형 의뢰예요 (판마다)."),
    "production": Kind(
        "생산 오더 현황", "발주서를 확정하면 생산 오더가 생산관리에 가요. 확인하면 Job이 생겨요."
    ),
}
LIMIT = 200


def rows_of(db: DB, kind: str, show: str = "open") -> tuple[list[dict[str, Any]], dict[str, int]]:
    """확정한 발주서마다 그 일(할 일 카드의 kind)의 상태. show=open이면 끝나지 않은 것만."""
    orders = db.scalars(
        select(SalesOrder)
        .where(SalesOrder.status == "confirmed")
        .order_by(SalesOrder.confirmed_at.desc().nulls_last(), SalesOrder.id.desc())
        .limit(LIMIT)
    ).all()
    rows: list[dict[str, Any]] = []
    counts = {"wait": 0, "ok": 0}
    for o in orders:
        task = next((t for t in order_tasks.tasks(db, o) if t.key == kind), None)
        if task is None or task.tone == "none":
            continue  # 이 일이 필요 없는 발주서
        counts[task.tone] = counts.get(task.tone, 0) + 1
        if show != "all" and task.tone != "wait":
            continue
        rows.append({"o": o, "task": task, "lines": order_tasks.top_lines(o)})
    return rows, counts


@router.get("/{kind}")
def status_list(
    request: Request,
    kind: str,
    db: DB,
    show: str | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.VIEW)
    k = KINDS.get(kind)
    if k is None:
        raise NotFoundError("없는 현황이에요.")
    show = "all" if show == "all" else "open"
    rows, counts = rows_of(db, kind, show)
    ctx: dict[str, Any] = {
        "page_title": k.title,
        "kind": kind,
        "k": k,
        "rows": rows,
        "counts": counts,
        "show": show,
    }
    return render(templates, request, "sales/order_status.html", ctx)
