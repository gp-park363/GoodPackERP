"""관리 › 공지 (12/22): 등록·수정·지금 내리기.

띠는 화면 틀(layout_v2.html, 포털 layout.html)이 _announce.html로 그린다."""

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select

from app.core import announce, clock
from app.core.announce import Announcement
from app.core.auth.permissions import ADMIN_SETTINGS
from app.core.auth.service import AuthInfo
from app.core.errors import NotFoundError
from app.web.erp.routers.masters import flash_redirect
from app.web.erp.templating import templates
from app.web.shared.auth import require
from app.web.shared.deps import DB, form_dict
from app.web.shared.templating import render

router = APIRouter(prefix="/admin/announcements")
ADMIN = Depends(require(ADMIN_SETTINGS))
BASE = "/admin/announcements"


def _get(db: DB, ann_id: int) -> Announcement:
    a = db.get(Announcement, ann_id)
    if a is None:
        raise NotFoundError("없는 공지예요.")
    return a


def _local(v: Any) -> str:
    """datetime-local 칸 값."""
    return clock.to_local(v).strftime("%Y-%m-%dT%H:%M") if v else ""


def _form(
    request: Request,
    a: Announcement | None,
    values: dict[str, Any],
    errors: dict[str, str] | None = None,
    status_code: int = 200,
) -> Response:
    return render(
        templates,
        request,
        "admin/announcement.html",
        {
            "page_title": a.title if a else "공지 등록",
            "a": a,
            "state": announce.state(a) if a else None,
            "values": values,
            "errors": errors or {},
            "apps": announce.APPS,
            "tones": announce.TONES,
            "action": f"{BASE}/{a.id}" if a else f"{BASE}/new",
        },
        status_code=status_code,
    )


@router.get("", response_class=HTMLResponse)
def list_page(request: Request, db: DB, _auth: AuthInfo = ADMIN) -> Response:
    rows = db.scalars(select(Announcement).order_by(Announcement.starts_at.desc()).limit(200))
    return render(
        templates,
        request,
        "admin/announcements.html",
        {
            "page_title": "공지",
            "rows": [(a, announce.state(a)) for a in rows],
            "apps": announce.APPS,
            "tones": announce.TONES,
        },
    )


@router.get("/new", response_class=HTMLResponse)
def new_page(request: Request, _auth: AuthInfo = ADMIN) -> Response:
    return _form(request, None, {"app": "both", "tone": "info"})


@router.post("/new")
def create(
    request: Request, db: DB, data: dict[str, Any] = Depends(form_dict), _auth: AuthInfo = ADMIN
) -> Response:
    try:
        a = announce.save(db, data)
    except announce.AnnounceErrors as e:
        return _form(request, None, data, e.errors, status_code=422)
    return flash_redirect(f"{BASE}/{a.id}", "created")


@router.get("/{ann_id}", response_class=HTMLResponse)
def detail(request: Request, ann_id: int, db: DB, _auth: AuthInfo = ADMIN) -> Response:
    a = _get(db, ann_id)
    values = {
        "app": a.app,
        "tone": a.tone,
        "title": a.title,
        "body": a.body or "",
        "starts_at": _local(a.starts_at),
        "ends_at": _local(a.ends_at),
        "show_on_login": a.show_on_login,
        "pinned": a.pinned,
    }
    return _form(request, a, values)


@router.post("/{ann_id}")
def update(
    request: Request,
    ann_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    _auth: AuthInfo = ADMIN,
) -> Response:
    a = _get(db, ann_id)
    try:
        announce.save(db, data, a)
    except announce.AnnounceErrors as e:
        return _form(request, a, data, e.errors, status_code=422)
    return flash_redirect(f"{BASE}/{a.id}", "saved")


@router.post("/{ann_id}/end")
def end(ann_id: int, db: DB, _auth: AuthInfo = ADMIN) -> Response:
    announce.end_now(db, _get(db, ann_id))
    return flash_redirect(f"{BASE}/{ann_id}", "announce_ended")
