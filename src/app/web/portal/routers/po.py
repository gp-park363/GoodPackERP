"""포털 발주 회신 (설계서 17.3): 열람 = 수신 → 수락(분할 확약)·조정·거절 → 일정 변경 → 출하 통지.

모든 조회·입력은 PartnerContext의 partner_id로 범위를 강제한다. 다른 협력사 발주는 '없음'(404).
"""

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response

from app.core import clock, setting
from app.core.auth.service import AuthInfo, ForbiddenError
from app.core.errors import BusinessError, NotFoundError
from app.domain.material import permissions as perm
from app.domain.material import receipt_diff, rules
from app.domain.material import service as mat
from app.domain.material.models import Delivery, PurchaseOrder, PurchaseOrderLine
from app.web.portal.templating import templates
from app.web.shared.auth import PartnerContext, current_auth, partner_context
from app.web.shared.deps import DB, form_dict
from app.web.shared.templating import render

router = APIRouter(prefix="/po")


def _need(auth: AuthInfo, code: str) -> None:
    if not auth.can(code):
        raise ForbiddenError()


def _actor(partner: PartnerContext) -> mat.Actor:
    return mat.Actor(partner.user_id, partner_id=partner.partner_id, method="portal")


def _back(po_id: int, msg: str) -> Response:
    return RedirectResponse(f"/po/{po_id}?msg={msg}", status_code=303)


def _dec(v: Any, label: str) -> Decimal | None:
    s = str(v or "").replace(",", "").strip()
    if not s:
        return None
    try:
        return Decimal(s)
    except InvalidOperation:
        raise BusinessError(f"{label}은(는) 숫자로 넣어 주세요.") from None


def _date(v: Any, label: str) -> date | None:
    s = str(v or "").strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        raise BusinessError(f"{label} 형식이 맞지 않아요.") from None


def _scope(
    db: DB, po_id: int, line_id: int, partner: PartnerContext
) -> tuple[PurchaseOrder, PurchaseOrderLine]:
    po = mat.get_po(db, po_id, partner_id=partner.partner_id)
    return po, mat.get_line(po, line_id)


def _delivery(line: PurchaseOrderLine, delivery_id: int) -> Delivery:
    d = next((d for d in line.deliveries if d.id == delivery_id), None)
    if d is None:
        raise NotFoundError("납품 일정을 찾을 수 없어요.")
    return d


@router.get("")
def po_list(
    request: Request,
    db: DB,
    view: str = "open",
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _need(auth, perm.PORTAL_PO_VIEW)
    pos = mat.portal_pos(db, partner.partner_id, open_only=view != "all")
    return render(
        templates,
        request,
        "po_list.html",
        {"page_title": "발주", "pos": pos, "view": view, "rules": rules, "nav": "po"},
    )


@router.get("/{po_id}")
def po_detail(
    request: Request,
    po_id: int,
    db: DB,
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _need(auth, perm.PORTAL_PO_VIEW)
    po = mat.get_po(db, po_id, partner_id=partner.partner_id)
    mat.mark_viewed(db, po)  # 열람 = 수신
    return render(
        templates,
        request,
        "po_detail.html",
        {
            "page_title": po.code,
            "po": po,
            "rules": rules,
            "nav": "po",
            "show_price": setting.get(db, setting.PORTAL_PRICE_EXPOSURE) == "own",
            "can_reply": auth.can(perm.PORTAL_PO_REPLY),
            "can_ship": auth.can(perm.PORTAL_PO_SHIP),
        },
    )


@router.get("/{po_id}/lines/{line_id}/deliveries/{delivery_id}/label")
def delivery_label(
    request: Request,
    po_id: int,
    line_id: int,
    delivery_id: int,
    db: DB,
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """납품 라벨: 바코드(발주번호-라인-차수)를 붙여 보내면 입고 때 스캔으로 찾는다."""
    _need(auth, perm.PORTAL_PO_VIEW)
    po, line = _scope(db, po_id, line_id, partner)
    d = _delivery(line, delivery_id)
    if po.status != "sent" or d.status not in ("confirmed", "shipped", "received"):
        raise BusinessError("라벨을 출력할 수 있는 납품 일정이 아니에요.")
    return templates.TemplateResponse(
        request,
        "delivery_label.html",
        {"po": po, "line": line, "d": d, "code": mat.delivery_code(db, d)},
    )


@router.post("/{po_id}/lines/{line_id}/accept")
def accept(
    po_id: int,
    line_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _need(auth, perm.PORTAL_PO_REPLY)
    po, line = _scope(db, po_id, line_id, partner)
    mat.accept(db, po, line, mat.parse_schedule(data), _actor(partner))
    return _back(po_id, "replied")


@router.post("/{po_id}/lines/{line_id}/adjust")
def adjust(
    po_id: int,
    line_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _need(auth, perm.PORTAL_PO_REPLY)
    po, line = _scope(db, po_id, line_id, partner)
    mat.request_adjust(
        db,
        po,
        line,
        _actor(partner),
        qty=_dec(data.get("adjust_qty"), "수량"),
        on=_date(data.get("adjust_date"), "날짜"),
        reason=(data.get("reason") or "").strip() or None,
    )
    return _back(po_id, "replied")


@router.post("/{po_id}/lines/{line_id}/reject")
def reject(
    po_id: int,
    line_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _need(auth, perm.PORTAL_PO_REPLY)
    po, line = _scope(db, po_id, line_id, partner)
    mat.reject(db, po, line, _actor(partner), (data.get("reason") or "").strip() or None)
    return _back(po_id, "replied")


@router.post("/{po_id}/lines/{line_id}/deliveries/{delivery_id}/change")
def change(
    po_id: int,
    line_id: int,
    delivery_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _need(auth, perm.PORTAL_PO_REPLY)
    po, line = _scope(db, po_id, line_id, partner)
    new = _date(data.get("new_date"), "새 날짜")
    if new is None:
        raise BusinessError("새 날짜를 넣어 주세요.")
    mat.change_schedule(
        db,
        po,
        line,
        _delivery(line, delivery_id),
        new,
        (data.get("reason") or "").strip() or None,
        _actor(partner),
    )
    return _back(po_id, "saved")


@router.post("/{po_id}/lines/{line_id}/deliveries/{delivery_id}/confirm")
def confirm_request(
    po_id: int,
    line_id: int,
    delivery_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """추가 납품·재납품 요청에 납품 날짜 확약 (12/22). 확약 뒤는 출하 통지 → 입고."""
    _need(auth, perm.PORTAL_PO_REPLY)
    po, line = _scope(db, po_id, line_id, partner)
    d = _delivery(line, delivery_id)
    receipt_diff.confirm_requested(
        db, po, line, d, _date(data.get("on"), "확약일"), _actor(partner)
    )
    return _back(po_id, "replied")


@router.post("/{po_id}/lines/{line_id}/deliveries/{delivery_id}/ship")
def ship(
    po_id: int,
    line_id: int,
    delivery_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _need(auth, perm.PORTAL_PO_SHIP)
    po, line = _scope(db, po_id, line_id, partner)
    d = _delivery(line, delivery_id)
    qty = _dec(data.get("qty"), "출하 수량") or d.qty
    mat.ship_notice(
        db,
        po,
        line,
        d,
        _actor(partner),
        shipped_on=_date(data.get("shipped_on"), "출하일") or clock.today(),
        qty=qty,
        vehicle=(data.get("vehicle") or "").strip() or None,
        supplier_lot=(data.get("supplier_lot") or "").strip() or None,
    )
    return _back(po_id, "shipped")
