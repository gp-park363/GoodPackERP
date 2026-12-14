"""포털: 고객 디자인팀 (변경 검토 3.7). 연결 고객의 디자인만: 데이터 등록·시안 컨펌.

디자인 확정·판 발주·디자인 검토 회신은 여기 없다 (사내만)."""

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse, Response, StreamingResponse

from app.core import files
from app.core.auth.service import AuthInfo, ForbiddenError
from app.domain.sales import design_team as team
from app.domain.sales import permissions as perm
from app.domain.sales import rules
from app.web.portal.templating import templates
from app.web.shared.auth import PartnerContext, current_auth, partner_context
from app.web.shared.deps import DB, form_dict
from app.web.shared.templating import render

router = APIRouter(prefix="/design")


def _need(auth: AuthInfo) -> None:
    if not auth.can(perm.PORTAL_DESIGN):
        raise ForbiddenError()


@router.get("")
def design_list(
    request: Request,
    db: DB,
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _need(auth)
    return render(
        templates,
        request,
        "design_list.html",
        {
            "page_title": "디자인",
            "rows": team.items(db, partner.partner_id),
            "rules": rules,
            "nav": "design",
        },
    )


@router.get("/items/{item_id}")
def design_item(
    request: Request,
    item_id: int,
    db: DB,
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _need(auth)
    item = team.get_item(db, partner.partner_id, item_id)
    return render(
        templates,
        request,
        "design_item.html",
        {
            "page_title": item.name,
            "item": item,
            "versions": team.versions(db, item),
            "rules": rules,
            "nav": "design",
        },
    )


@router.post("/items/{item_id}/upload")
def upload(
    item_id: int,
    db: DB,
    file: UploadFile | None = File(None),
    note: str = Form(""),
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _need(auth)
    item = team.get_item(db, partner.partner_id, item_id)
    obj = (
        files.store(db, file.file, file.filename, "design", file.content_type)
        if file is not None and file.filename
        else None
    )
    team.upload(db, partner.partner_id, item, obj, note)
    return RedirectResponse(f"/design/items/{item_id}?msg=design_uploaded", status_code=303)


@router.post("/{design_id}/reply")
def reply(
    design_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _need(auth)
    d = team.get_design(db, partner.partner_id, design_id)
    result = str(data.get("result") or "")
    team.reply(
        db,
        partner.partner_id,
        d,
        result,
        replied_by=auth.name,
        changes=str(data.get("changes") or "").strip() or None,
    )
    msg = "design_confirmed" if result == "confirmed" else "revision"
    return RedirectResponse(f"/design/items/{d.item_id}?msg={msg}", status_code=303)


@router.get("/files/{file_id}")
def proof_file(
    file_id: int,
    db: DB,
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _need(auth)
    team.proof_file(db, partner.partner_id, file_id)
    obj, fh = files.open_for_download(db, file_id, purpose="고객 디자인팀 시안")
    return StreamingResponse(
        fh,
        media_type=obj.content_type or "application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(obj.original_name)}"},
    )
