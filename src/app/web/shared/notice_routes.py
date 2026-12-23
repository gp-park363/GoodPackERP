"""받은 알림 (내부 ERP·포털 공용, 12/21): 목록, 열면 읽음, 모두 읽음, 1분마다 새 알림 확인.

권한 없이 로그인만 하면 본인(협력사는 그 회사) 알림을 본다. 알림을 쌓는 쪽은 core/notify.py.
"""

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from jinja2_fragments.fastapi import Jinja2Blocks

from app.core import notify, system
from app.core.auth.service import AppName, AuthInfo
from app.core.db import SessionLocal
from app.core.errors import NotFoundError
from app.domain.material.permissions import PORTAL_PO_VIEW
from app.domain.mes.permissions import PORTAL_OS_VIEW
from app.web.shared.auth import POLL_PATH, current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

LIMIT = 100


def inbox_of(auth: AuthInfo) -> notify.Inbox:
    if auth.partner_id is None:
        return notify.Inbox(user_id=auth.user_id)
    hide: list[str] = []
    if not auth.can(PORTAL_PO_VIEW):
        hide.append("/po/%")
    if not auth.can(PORTAL_OS_VIEW):
        hide += ["/os%", "/"]  # "/": 금형·판 수령 (오늘 할 일의 외주 부분)
    return notify.Inbox(partner_id=auth.partner_id, hide_links=tuple(hide))


def notice_count(request: Request) -> int:
    """상단 표시용 안 읽은 알림 수. 요청마다 한 번만 읽는다."""
    auth: AuthInfo | None = getattr(request.state, "auth", None)
    if auth is None:
        return 0
    cached: int | None = getattr(request.state, "notice_count", None)
    if cached is None:
        with SessionLocal() as db:
            cached = notify.unread_count(db, inbox_of(auth))
        request.state.notice_count = cached
    return cached


def make_notice_router(app: AppName, templates: Jinja2Blocks) -> APIRouter:
    router = APIRouter()
    templates.env.globals["notice_count"] = notice_count

    @router.get("/notifications")
    def page(
        request: Request, db: DB, show: str = "unread", auth: AuthInfo = Depends(current_auth)
    ) -> Response:
        box = inbox_of(auth)
        show = "all" if show == "all" else "unread"
        return render(
            templates,
            request,
            "notifications.html",
            {
                "page_title": "알림",
                "nav": "notices",
                "show": show,
                "notices": notify.received(db, box, unread_only=show == "unread", limit=LIMIT),
                "unread": notify.unread_count(db, box),
                "limit": LIMIT,
            },
        )

    @router.get(POLL_PATH)
    def poll(db: DB, after: int | None = None, auth: AuthInfo = Depends(current_auth)) -> Response:
        """안 읽은 수와, 화면이 마지막으로 본 번호(after) 뒤에 온 알림."""
        if auth.kind == "internal":
            system.maybe_watch()  # 워커가 멈춰도 시스템 관리자에게 알림이 가게 (12/23, 5분에 한 번)
        box = inbox_of(auth)
        newest = notify.received(db, box, limit=1)
        fresh = notify.unread_count(db, box, after) if after is not None else 0
        first = notify.received(db, box, unread_only=True, limit=1) if fresh else []
        return JSONResponse(
            {
                "unread": notify.unread_count(db, box),
                "last": newest[0].id if newest else 0,
                "fresh": fresh,
                "id": first[0].id if first else None,
                "title": first[0].title if first else None,
            },
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/notifications/{notification_id}/open")
    def open_notice(
        notification_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
    ) -> Response:
        n = notify.open_one(db, inbox_of(auth), notification_id)
        if n is None:
            raise NotFoundError("알림을 찾을 수 없어요.")
        return RedirectResponse(n.link or "/notifications", status_code=303)

    @router.post("/notifications/read-all")
    def read_all(
        db: DB, up_to: int = Form(...), auth: AuthInfo = Depends(current_auth)
    ) -> Response:
        notify.read_all(db, inbox_of(auth), up_to)
        back = "/" if app == "portal" else "/notifications"
        return RedirectResponse(f"{back}?msg=notices_read", status_code=303)

    return router
