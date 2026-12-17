"""설비 점검·수리·고장 이력 (12/14). 설비 정보 입력은 설비 대장 화면.

12/17 설비 관리는 관리부 역할, 메뉴는 자재구매 › 설비 (설비 대장 · 수리 내역).
수리 내역 = 모든 설비의 이력을 한 화면에서 보고 넣는다."""

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import select

from app.core import clock
from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import permissions as perm
from app.domain.masterdata import service as md
from app.domain.masterdata.models import (
    EQUIPMENT_LOG_KIND,
    EQUIPMENT_STATUS,
    Equipment,
    Partner,
)
from app.web.erp.routers.masters import flash_redirect, require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB, form_dict
from app.web.shared.templating import render

router = APIRouter(prefix="/equipment")


def _num(v: Any, label: str) -> Decimal | None:
    s = str(v or "").replace(",", "").strip()
    try:
        return Decimal(s) if s else None
    except InvalidOperation:
        raise BusinessError(f"{label}은(는) 숫자로 넣어 주세요.") from None


def _day(v: Any) -> date | None:
    s = str(v or "").strip()
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        raise BusinessError("날짜 형식이 맞지 않아요.") from None


def _add(db: DB, eq: Equipment, data: dict[str, Any]) -> None:
    pid = str(data.get("partner_id") or "")
    md.add_equipment_log(
        db,
        eq,
        {
            "occurred_on": _day(data.get("occurred_on")),
            "kind": data.get("kind"),
            "content": data.get("content"),
            "cost": _num(data.get("cost"), "비용"),
            "downtime_hours": _num(data.get("downtime_hours"), "멈춘 시간"),
            "partner_id": int(pid) if pid.isdigit() else None,
            "status_after": data.get("status_after"),
        },
    )


def _equipment(db: DB, equipment_id: Any) -> Equipment:
    eq = db.get(Equipment, int(equipment_id)) if str(equipment_id or "").isdigit() else None
    if eq is None:
        raise NotFoundError("설비를 찾을 수 없어요.")
    return eq


@router.get("/logs")
def log_list(
    request: Request,
    db: DB,
    equipment: str = "",
    kind: str = "",
    start: str = "",
    end: str = "",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """자재구매 › 설비 › 수리 내역 (12/17): 모든 설비의 점검·수리·고장 이력."""
    require_perm(auth, "masterdata.view")
    eq_id = int(equipment) if equipment.isdigit() else None
    logs = md.equipment_log_list(
        db,
        equipment_id=eq_id,
        kind=kind if kind in EQUIPMENT_LOG_KIND else None,
        start=_day(start),
        end=_day(end),
    )
    equipments = list(db.scalars(select(Equipment).order_by(Equipment.code)))
    return render(
        templates,
        request,
        "equipment/logs.html",
        {
            "page_title": "수리 내역",
            "logs": logs,
            "equipments": equipments,
            "names": {e.id: e for e in equipments},
            "kinds": EQUIPMENT_LOG_KIND,
            "statuses": EQUIPMENT_STATUS,
            "status_default": md.LOG_STATUS_DEFAULT,
            "partners": list(
                db.scalars(
                    select(Partner).where(Partner.is_active.is_(True)).order_by(Partner.name)
                )
            ),
            "f": {"equipment": eq_id, "kind": kind, "start": start, "end": end},
            "total_cost": sum((lg.cost or 0) for lg in logs),
            "total_down": sum((lg.downtime_hours or 0) for lg in logs),
            "today": clock.today(),
            "can_log": auth.can(perm.EQUIPMENT_LOG),
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


@router.post("/logs")
def add_log_any(
    db: DB, data: dict[str, Any] = Depends(form_dict), auth: AuthInfo = Depends(current_auth)
) -> Response:
    """수리 내역 화면에서 설비를 골라 이력 넣기."""
    require_perm(auth, perm.EQUIPMENT_LOG)
    _add(db, _equipment(db, data.get("equipment_id")), data)
    return flash_redirect("/equipment/logs", "saved")


@router.post("/{equipment_id}/logs")
def add_log(
    equipment_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.EQUIPMENT_LOG)
    eq = _equipment(db, equipment_id)
    _add(db, eq, data)
    return flash_redirect(f"/masterdata/equipment/{eq.id}", "saved")
