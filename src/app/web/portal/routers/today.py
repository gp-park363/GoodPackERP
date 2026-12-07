from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response

from app.core.auth.service import AuthInfo
from app.domain.material import permissions as perm
from app.domain.material import rules
from app.domain.material import service as mat
from app.domain.mes import permissions as mes_perm
from app.domain.mes import service as mes
from app.web.portal.templating import templates
from app.web.shared.auth import PartnerContext, current_auth, partner_context
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter()


@router.get("/", response_class=HTMLResponse)
def today(
    request: Request,
    db: DB,
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """오늘 할 일 (17.7): 회신할 발주 · 7일 안 출하할 납품 · 외주 회신·수령·작업·출고.

    partner_id로 범위를 강제한다.
    """
    t = mat.portal_today(db, partner.partner_id) if auth.can(perm.PORTAL_PO_VIEW) else None
    o = mes.portal_os_today(db, partner.partner_id) if auth.can(mes_perm.PORTAL_OS_VIEW) else None
    os_of_move = {}
    if o:
        for mv in o.to_receive:
            os_of_move[mv.id] = mv.outsource_order_id
    return render(
        templates,
        request,
        "today.html",
        {
            "page_title": "오늘 할 일",
            "t": t,
            "o": o,
            "os_of_move": os_of_move,
            "wo_of": lambda os: mes.os_wo(db, os),
            "rules": rules,
            "nav": "today",
        },
    )
