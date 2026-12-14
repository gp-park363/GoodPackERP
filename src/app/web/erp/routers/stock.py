"""재고 위치·이동 화면 (12/14): 창고·위치별 Lot을 보고 다른 위치로 옮긴다.

완제품은 끝난 공정의 완료 재고 위치에 먼저 쌓인다. 출하팀이 필요할 때 완제품 창고 등으로 옮긴다."""

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from app.core.auth.service import AuthInfo
from app.domain.masterdata import rules as md_rules
from app.domain.material import stock
from app.domain.shipping import permissions as perm
from app.web.erp.routers.masters import flash_redirect, require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB, form_dict
from app.web.shared.templating import render

router = APIRouter(prefix="/stock")


def _int(v: Any) -> int | None:
    s = str(v or "").strip()
    return int(s) if s.isdigit() else None


@router.get("")
def stock_list(
    request: Request,
    db: DB,
    warehouse: str = "",
    location: str = "",
    category: str = "",
    q: str = "",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.VIEW)
    f = stock.StockFilter(
        warehouse_id=_int(warehouse),
        location_id=_int(location),
        category=category or None,
        q=q or None,
    )
    rows = stock.lots(db, f)
    return render(
        templates,
        request,
        "stock/list.html",
        {
            "page_title": "재고 이동",
            "rows": rows,
            "warehouses": stock.warehouses(db),
            "locations": stock.locations(db),
            "f": f,
            "warehouse": warehouse,
            "location": location,
            "category": category,
            "q": q,
            "UNPLACED": stock.UNPLACED,
            "categories": md_rules.CATEGORIES,
            "moves": stock.recent_moves(db),
            "can_move": auth.can(perm.STOCK_MOVE),
        },
    )


@router.post("/move")
def move(
    db: DB, data: dict[str, Any] = Depends(form_dict), auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.STOCK_MOVE)
    ids = [int(k.removeprefix("lot-")) for k in data if k.startswith("lot-") and k[4:].isdigit()]
    moved = stock.move(db, ids, _int(data.get("to_location_id")) or 0, data.get("note"))
    back = str(data.get("back") or "/stock")
    if not back.startswith("/stock"):
        back = "/stock"
    return flash_redirect(back, "stock_moved" if moved else "stock_same")
