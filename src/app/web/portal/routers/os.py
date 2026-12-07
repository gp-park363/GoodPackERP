"""포털 외주 (설계서 17.4~17.6): 발주 열람·회신 → 재공 수령 확인 → 작업 실적 → 출고(직송·사내 반입).

모든 조회·입력은 PartnerContext의 partner_id로 범위를 강제한다. 다른 외주사 발주는 '없음'(404).
외주사에게는 요청 완료일만 보이고, 고객명은 설정(미결 12)에 따라 가린다.
"""

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response

from app.core import setting
from app.core.auth.service import AuthInfo, ForbiddenError
from app.core.errors import BusinessError, NotFoundError
from app.domain.mes import permissions as perm
from app.domain.mes import rules
from app.domain.mes import service as mes
from app.domain.mes.models import LotMove
from app.web.portal.templating import templates
from app.web.shared.auth import PartnerContext, current_auth, partner_context
from app.web.shared.deps import DB, form_dict
from app.web.shared.templating import render

router = APIRouter(prefix="/os")


def _need(auth: AuthInfo, code: str) -> None:
    if not auth.can(code):
        raise ForbiddenError()


def _actor(partner: PartnerContext) -> mes.Actor:
    return mes.Actor(partner.user_id, partner_id=partner.partner_id, method="portal")


def _back(os_id: int, msg: str) -> Response:
    return RedirectResponse(f"/os/{os_id}?msg={msg}", status_code=303)


def _dec(v: Any, label: str, *, required: bool = True) -> Decimal:
    s = str(v or "").replace(",", "").strip()
    if not s:
        if required:
            raise BusinessError(f"{label}을(를) 넣어 주세요.")
        return Decimal(0)
    try:
        return Decimal(s)
    except InvalidOperation:
        raise BusinessError(f"{label}은(는) 숫자로 넣어 주세요.") from None


def _date(v: Any) -> date | None:
    s = str(v or "").strip()
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        raise BusinessError("날짜 형식이 맞지 않아요.") from None


def customer_label(db: DB, name: str) -> str:
    """고객명 마스킹 (미결 12): 첫 글자만 남긴다."""
    if not setting.get(db, setting.PORTAL_MASK_CUSTOMER):
        return name
    return (name[:1] + "○" * max(len(name) - 1, 2)) if name else ""


@router.get("")
def os_list(
    request: Request,
    db: DB,
    view: str = "open",
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _need(auth, perm.PORTAL_OS_VIEW)
    oss = mes.portal_os(db, partner.partner_id, open_only=view != "all")
    return render(
        templates,
        request,
        "os_list.html",
        {
            "page_title": "외주",
            "oss": oss,
            "wos": {o.id: mes.os_wo(db, o) for o in oss},
            "stage": {o.id: mes.os_stage(db, o) for o in oss},
            "view": view,
            "rules": rules,
            "nav": "os",
        },
    )


@router.get("/{os_id}")
def os_detail(
    request: Request,
    os_id: int,
    db: DB,
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _need(auth, perm.PORTAL_OS_VIEW)
    os = mes.get_os(db, os_id, partner_id=partner.partner_id)
    mes.mark_os_viewed(os)  # 열람 = 수신
    wo = mes.os_wo(db, os)
    job = mes.job_of(db, wo)
    piece = mes.piece_of(db, wo)
    move = mes.open_move(db, job, piece)
    nxt = mes.next_wo(db, wo)
    return render(
        templates,
        request,
        "os_detail.html",
        {
            "page_title": os.code,
            "os": os,
            "wo": wo,
            "job": job,
            "piece": piece,
            "items": [ji.item for ji in job.items] if piece is None else [piece.item],
            "customer": customer_label(db, job.order.customer.name),
            "stage": mes.os_stage(db, os),
            "move": move if move and move.to_partner_id == partner.partner_id else None,
            "result": mes.result_of(db, wo),
            "default_input": mes.input_qty(db, wo),
            "next_to": (
                nxt.partner.name
                if nxt is not None and nxt.is_outsourced and nxt.partner
                else "좋은상자 (사내 반입)"
            ),
            "rules": rules,
            "nav": "os",
            "can_reply": auth.can(perm.PORTAL_OS_REPLY),
            "can_result": auth.can(perm.PORTAL_OS_RESULT),
            "can_ship": auth.can(perm.PORTAL_OS_SHIP),
        },
    )


@router.post("/{os_id}/reply")
def os_reply(
    os_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _need(auth, perm.PORTAL_OS_REPLY)
    os = mes.get_os(db, os_id, partner_id=partner.partner_id)
    mes.os_reply(
        db,
        os,
        _actor(partner),
        str(data.get("kind") or ""),
        start=_date(data.get("start_plan")),
        finish=_date(data.get("finish_plan")),
        reason=(data.get("reason") or "").strip() or None,
    )
    return _back(os_id, "replied")


@router.post("/{os_id}/receive/{move_id}")
def os_receive(
    os_id: int,
    move_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _need(auth, perm.PORTAL_OS_RESULT)
    mes.get_os(db, os_id, partner_id=partner.partner_id)
    move = db.get(LotMove, move_id)
    if move is None or move.to_partner_id != partner.partner_id:
        raise NotFoundError("출고를 찾을 수 없어요.")
    mes.receive_move(
        db,
        move,
        _actor(partner),
        _dec(data.get("received_qty"), "받은 수량"),
        (data.get("diff_reason") or "").strip() or None,
    )
    return _back(os_id, "received_lot")


@router.post("/{os_id}/result")
def os_result(
    os_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _need(auth, perm.PORTAL_OS_RESULT)
    os = mes.get_os(db, os_id, partner_id=partner.partner_id)
    mes.record_result(
        db,
        mes.os_wo(db, os),
        _actor(partner),
        input_qty=_dec(data.get("input_qty"), "투입 수량"),
        good_qty=_dec(data.get("good_qty"), "양품 수량"),
        defect_qty=_dec(data.get("defect_qty"), "불량 수량", required=False),
        defect_reason=data.get("defect_reason") or None,
        note=(data.get("note") or "").strip() or None,
    )
    return _back(os_id, "result")


@router.post("/{os_id}/ship")
def os_ship(
    os_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _need(auth, perm.PORTAL_OS_SHIP)
    os = mes.get_os(db, os_id, partner_id=partner.partner_id)
    mes.ship(
        db,
        mes.os_wo(db, os),
        _actor(partner),
        qty=_dec(data.get("qty"), "보낼 수량") if data.get("qty") else None,
        note=(data.get("note") or "").strip() or None,
    )
    return _back(os_id, "shipped_lot")
