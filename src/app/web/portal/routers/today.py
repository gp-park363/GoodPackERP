from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response

from app.web.portal.templating import templates
from app.web.shared.auth import PartnerContext, partner_context
from app.web.shared.templating import render

router = APIRouter()


@router.get("/", response_class=HTMLResponse)
def today(request: Request, partner: PartnerContext = Depends(partner_context)) -> Response:
    # 오늘 할 일은 M3(발주 회신)부터 채운다. 서비스 함수에는 partner를 넘겨 범위를 강제한다.
    return render(templates, request, "today.html", {"page_title": "오늘 할 일", "tasks": []})
