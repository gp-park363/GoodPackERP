from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app.core import notify
from app.core.auth.service import AuthInfo, ForbiddenError
from app.core.errors import BusinessError, NotFoundError
from app.domain.material import permissions as perm
from app.domain.material import rules
from app.domain.material import service as mat
from app.domain.material.models import PurchaseOrder, PurchaseOrderLine
from app.domain.mes import assets as consign
from app.domain.mes import permissions as mes_perm
from app.domain.mes import service as mes
from app.domain.production import tooling
from app.web.portal.templating import templates
from app.web.shared.auth import PartnerContext, current_auth, partner_context
from app.web.shared.deps import DB, form_dict
from app.web.shared.notice_routes import inbox_of
from app.web.shared.templating import render

router = APIRouter()


@router.get("/", response_class=HTMLResponse)
def today(
    request: Request,
    db: DB,
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """오늘 할 일 (17.7): 새 알림 · 회신할 발주 · 7일 안 출하할 납품 · 외주 회신·수령·작업·출고.

    partner_id로 범위를 강제한다.
    """
    box = inbox_of(auth)
    t = mat.portal_today(db, partner.partner_id) if auth.can(perm.PORTAL_PO_VIEW) else None
    o = mes.portal_os_today(db, partner.partner_id) if auth.can(mes_perm.PORTAL_OS_VIEW) else None
    os_of_move = {}
    if o:
        for mv in o.to_receive:
            os_of_move[mv.id] = mv.outsource_order_id
    # 금형·판 (12/17): 사급 출고된 목형·판, 판 업체가 바로 보낸 박·수지판
    asset_in = consign.incoming(db, partner.partner_id) if o is not None else []
    plate_in = tooling.deliveries(db, partner.partner_id) if o is not None else []
    direct = {}  # 직납 자재: 납품 일정 → (발주 라인, 발주서)
    for d in o.to_receive_material if o else []:
        ln = db.get(PurchaseOrderLine, d.line_id)
        assert ln is not None
        direct[d.id] = (ln, db.get(PurchaseOrder, ln.po_id))
    return render(
        templates,
        request,
        "today.html",
        {
            "page_title": "오늘 할 일",
            "t": t,
            "o": o,
            "os_of_move": os_of_move,
            "asset_in": asset_in,
            "plate_in": plate_in,
            "plate_names": {"PP04": "박·형압판", "PP05": "수지판"},
            "direct": direct,
            "wo_of": lambda os: mes.os_wo(db, os),
            "rules": rules,
            "nav": "today",
            "notices": notify.received(db, box, unread_only=True, limit=5),
            "unread": notify.unread_count(db, box),
        },
    )


@router.post("/receipts/{delivery_id}")
def receive_direct(
    delivery_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """공급사 직납 원지·원단 수령 확인 → 외주처 보관 재고 (14.5, 17.4). 차이는 사유와 함께."""
    if not auth.can(mes_perm.PORTAL_OS_RESULT):
        raise ForbiddenError()
    d = next((x for x in mat.direct_receipts(db, partner.partner_id) if x.id == delivery_id), None)
    if d is None:
        raise NotFoundError("납품 일정을 찾을 수 없어요.")
    raw = str(data.get("received_qty") or "").replace(",", "").strip()
    try:
        qty = Decimal(raw)
    except InvalidOperation:
        raise BusinessError("받은 수량을 숫자로 넣어 주세요.") from None
    mat.receive(
        db,
        d,
        qty,
        None,
        actor=mat.Actor(partner.user_id, partner_id=partner.partner_id),
        diff_reason=str(data.get("diff_reason") or "") or None,
    )
    return RedirectResponse("/?msg=received_material", status_code=303)
