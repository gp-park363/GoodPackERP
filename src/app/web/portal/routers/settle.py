"""포털 정산 (12/18): 우리가 확정한 그 협력사의 매입·외주 정산서를 본다.

협력사 역할은 두 가지: 회신·실적·출고 / 정산. 다른 협력사 정산서는 '없음'(404).
"""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import select

from app.core.auth.service import AuthInfo, ForbiddenError
from app.core.errors import NotFoundError
from app.domain.costing import permissions as perm
from app.domain.costing.models import SETTLEMENT_KIND_LABEL, Settlement
from app.web.portal.templating import templates
from app.web.shared.auth import PartnerContext, current_auth, partner_context
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/settlements")


def _need(auth: AuthInfo) -> None:
    if not auth.can(perm.PORTAL_SETTLEMENT):
        raise ForbiddenError()


@router.get("")
def settlement_list(
    request: Request,
    db: DB,
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _need(auth)
    rows = db.scalars(
        select(Settlement)
        .where(Settlement.partner_id == partner.partner_id, Settlement.status == "confirmed")
        .order_by(Settlement.month.desc(), Settlement.kind)
        .limit(60)
    ).all()
    return render(
        templates,
        request,
        "settlement_list.html",
        {"page_title": "정산", "rows": rows, "kinds": SETTLEMENT_KIND_LABEL, "nav": "settle"},
    )


@router.get("/{settlement_id}")
def settlement_detail(
    request: Request,
    settlement_id: int,
    db: DB,
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _need(auth)
    s = db.get(Settlement, settlement_id)
    if s is None or s.partner_id != partner.partner_id or s.status != "confirmed":
        raise NotFoundError("정산서를 찾을 수 없어요.")
    return render(
        templates,
        request,
        "settlement_detail.html",
        {
            "page_title": f"{s.month} {SETTLEMENT_KIND_LABEL[s.kind]} 정산",
            "s": s,
            "kinds": SETTLEMENT_KIND_LABEL,
            "nav": "settle",
        },
    )
