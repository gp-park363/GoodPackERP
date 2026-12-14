"""설비 점검·수리·고장 이력 (12/14). 설비 정보 입력은 기준정보 > 설비 화면."""

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Depends
from fastapi.responses import Response

from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import permissions as perm
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Equipment
from app.web.erp.routers.masters import flash_redirect, require_perm
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB, form_dict

router = APIRouter(prefix="/equipment")


def _num(v: Any, label: str) -> Decimal | None:
    s = str(v or "").replace(",", "").strip()
    try:
        return Decimal(s) if s else None
    except InvalidOperation:
        raise BusinessError(f"{label}은(는) 숫자로 넣어 주세요.") from None


@router.post("/{equipment_id}/logs")
def add_log(
    equipment_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.EQUIPMENT_LOG)
    eq = db.get(Equipment, equipment_id)
    if eq is None:
        raise NotFoundError("설비를 찾을 수 없어요.")
    on = str(data.get("occurred_on") or "").strip()
    try:
        occurred_on = date.fromisoformat(on) if on else None
    except ValueError:
        raise BusinessError("날짜 형식이 맞지 않아요.") from None
    pid = str(data.get("partner_id") or "")
    md.add_equipment_log(
        db,
        eq,
        {
            "occurred_on": occurred_on,
            "kind": data.get("kind"),
            "content": data.get("content"),
            "cost": _num(data.get("cost"), "비용"),
            "downtime_hours": _num(data.get("downtime_hours"), "멈춘 시간"),
            "partner_id": int(pid) if pid.isdigit() else None,
            "status_after": data.get("status_after"),
        },
    )
    return flash_redirect(f"/masterdata/equipment/{eq.id}", "saved")
