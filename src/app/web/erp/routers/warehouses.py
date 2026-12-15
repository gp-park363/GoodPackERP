"""창고 상세의 위치 관리 (12/15): 창고 화면에서 위치를 추가·수정·뺀다.
목록 전체는 기준정보 > 창고 위치 화면 (엑셀 일괄 등록 포함)."""

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from app.core.auth.service import AuthInfo
from app.core.errors import NotFoundError
from app.domain.masterdata import permissions as perm
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Location, Warehouse
from app.web.erp.routers.masters import require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB, form_dict
from app.web.shared.templating import render

router = APIRouter(prefix="/masterdata/warehouses/{warehouse_id}/locations")


def _wh(db: DB, warehouse_id: int) -> Warehouse:
    wh = db.get(Warehouse, warehouse_id)
    if wh is None:
        raise NotFoundError("창고를 찾을 수 없어요.")
    return wh


def _loc(db: DB, wh: Warehouse, location_id: int) -> Location:
    loc = db.get(Location, location_id)
    if loc is None or loc.warehouse_id != wh.id:
        raise NotFoundError("위치를 찾을 수 없어요.")
    return loc


def _section(request: Request, db: DB, wh: Warehouse, toast: str) -> Response:
    return render(
        templates,
        request,
        "masters/_warehouse_locations.html",
        {"obj": wh, "detail": {"locations": md.warehouse_locations(db, wh.id)}},
        toast=toast,
    )


@router.post("")
def add(
    request: Request,
    warehouse_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.WAREHOUSE_EDIT)
    wh = _wh(db, warehouse_id)
    loc = md.add_location(db, wh, data.get("code"), data.get("name"))
    return _section(request, db, wh, f"위치 {loc.code}을(를) 추가했어요")


@router.post("/{location_id}")
def update(
    request: Request,
    warehouse_id: int,
    location_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.WAREHOUSE_EDIT)
    wh = _wh(db, warehouse_id)
    loc = _loc(db, wh, location_id)
    md.update_location(db, loc, data.get("code"), data.get("name"), data.get("is_active") == "on")
    return _section(request, db, wh, "위치를 고쳤어요")


@router.post("/{location_id}/delete")
def delete(
    request: Request,
    warehouse_id: int,
    location_id: int,
    db: DB,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.WAREHOUSE_EDIT)
    wh = _wh(db, warehouse_id)
    md.delete_location(db, _loc(db, wh, location_id))
    return _section(request, db, wh, "위치를 뺐어요")
