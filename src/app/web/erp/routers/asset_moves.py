"""금형·판 사급 (12/17): 외주 발주 화면에서 사급 출고, 대리 수령 확인, 반납.
외주 담당(outsource.edit)이 한다. 외주처는 포털에서 수령 확인·반납한다 (portal/routers/os.py)."""

from typing import Any

from fastapi import APIRouter, Depends
from fastapi.responses import Response

from app.core.auth.service import AuthInfo
from app.core.errors import NotFoundError
from app.domain.masterdata.models import Asset
from app.domain.mes import assets as consign
from app.domain.mes import permissions as perm
from app.domain.mes import service as mes
from app.web.erp.routers.masters import flash_redirect, require_perm
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB, form_dict

router = APIRouter()


def _back(data: dict[str, Any], default: str) -> str:
    back = str(data.get("back") or "")
    return back if back.startswith("/") and not back.startswith("//") else default


def _asset(db: DB, asset_id: int) -> Asset:
    asset = db.get(Asset, asset_id)
    if asset is None:
        raise NotFoundError("금형·판을 찾을 수 없어요.")
    return asset


@router.post("/outsource/orders/{os_id}/assets/{asset_id}/ship")
def ship(
    os_id: int,
    asset_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """사급 출고: 그 외주 발주의 외주처로. 다른 외주처에 있으면 그 외주처 출고를 대리 입력."""
    require_perm(auth, perm.OS_EDIT)
    os = mes.get_os(db, os_id)
    asset = _asset(db, asset_id)
    if asset.id not in {a.id for a, _ in consign.os_assets(db, os)}:
        raise NotFoundError("이 외주 공정에 쓰는 금형·판이 아니에요.")
    actor = mes.Actor(auth.user_id, method="phone", is_proxy=asset.holder_partner_id is not None)
    consign.ship(
        db,
        asset,
        actor,
        to_partner_id=os.partner_id,
        os=os,
        note=str(data.get("note") or "").strip() or None,
    )
    return flash_redirect(f"/outsource/orders/{os_id}", "asset_shipped")


@router.post("/assets/moves/{move_id}/receive")
def receive(
    move_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """사내 반납 수령 확인, 또는 외주처 수령 대리 확인 (전화로 받은 경우)."""
    require_perm(auth, perm.OS_EDIT)
    mv = consign.get_move(db, move_id)
    consign.receive(
        db, mv, mes.Actor(auth.user_id, method="phone", is_proxy=mv.to_partner_id is not None)
    )
    return flash_redirect(_back(data, consign.register_url(mv.asset)), "asset_received")


@router.post("/assets/moves/{move_id}/cancel")
def cancel(
    move_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.OS_EDIT)
    mv = consign.get_move(db, move_id)
    consign.cancel(db, mv)
    return flash_redirect(_back(data, consign.register_url(mv.asset)), "asset_cancelled")


@router.post("/assets/{asset_id}/return")
def return_(
    asset_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """외주처 → 사내 반납 출고 대리 입력. 받으면 사내에서 수령 확인."""
    require_perm(auth, perm.OS_EDIT)
    asset = _asset(db, asset_id)
    consign.ship(
        db, asset, mes.Actor(auth.user_id, method="phone", is_proxy=True), to_partner_id=None
    )
    return flash_redirect(_back(data, consign.register_url(asset)), "asset_returning")
