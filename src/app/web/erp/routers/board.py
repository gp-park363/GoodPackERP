"""게시판 (12/25): 모든 부서 공통 소통 채널. 글·답글·첨부, 대상·받는 부서, 승인 요청은 글에서 승인.

사내 사용자는 모두 보고 쓴다 (내부 공유). 대상 문서 화면은 그 문서 권한대로 열린다.
"""

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse, Response, StreamingResponse

from app.core import files
from app.core.auth.service import AuthInfo, ForbiddenError
from app.core.errors import BusinessError, NotFoundError
from app.domain.board import hooks
from app.domain.board import service as board
from app.domain.board.models import BoardFile
from app.domain.production import changes
from app.web.erp.routers.masters import flash_redirect
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.responses import redirect
from app.web.shared.templating import render

router = APIRouter(prefix="/board")

VIEWS = {"mine": "내 부서로 온 글", "written": "내가 쓴 글", "all": "전체"}


def _internal(auth: AuthInfo) -> None:
    if auth.kind != "internal":
        raise ForbiddenError()


def _uploads(items: list[UploadFile] | None) -> list[tuple[Any, str, str | None]]:
    return [(u.file, u.filename or "", u.content_type) for u in items or [] if u.filename]


@router.get("")
def board_list(
    request: Request,
    db: DB,
    view: str = "mine",
    category: str | None = None,
    status: str | None = None,
    entity: str | None = None,
    q: str | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _internal(auth)
    view = view if view in VIEWS else "mine"
    f = board.Filter(view=view, category=category, status=status, entity=entity, q=q)
    posts = board.listing(db, auth.user_id, f)
    return render(
        templates,
        request,
        "board/list.html",
        {
            "page_title": "게시판",
            "posts": posts,
            "f": f,
            "views": VIEWS,
            "my_depts": board.user_depts(db, auth.user_id),
            "open_count": board.open_count(db, auth.user_id),
            **_labels(),
        },
    )


def _labels() -> dict[str, Any]:
    return {
        "categories": board.CATEGORY,
        "category_chips": board.CATEGORY_CHIP,
        "statuses": board.STATUS,
        "status_chips": board.STATUS_CHIP,
        "depts": board.DEPTS,
        "targets": board.TARGETS,
        "dept_labels": board.dept_labels,
        "target_url": board.target_url,
    }


@router.get("/new")
def new_form(
    request: Request,
    db: DB,
    entity: str | None = None,
    entity_id: int | None = None,
    category: str = "question",
    dept: list[str] | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _internal(auth)
    label = None
    if entity in board.TARGETS and entity_id:
        label = board.target_label(board.load_target(db, entity, entity_id))
    else:
        entity, entity_id = None, None
    return render(
        templates,
        request,
        "board/new.html",
        {
            "page_title": "게시판 글쓰기",
            "values": {
                "category": category if category in board.CATEGORY else "question",
                "entity": entity or "",
                "entity_id": entity_id or "",
                "entity_label": label or "",
                "depts": dept or [],
            },
            **_labels(),
        },
    )


@router.get("/targets")
def target_options(
    request: Request, db: DB, entity: str = "", auth: AuthInfo = Depends(current_auth)
) -> Response:
    """대상 고르기: 종류를 고르면 그 종류의 이름 검색 칸 (최근 것부터)."""
    _internal(auth)
    return render(
        templates,
        request,
        "board/_target_pick.html",
        {"entity": entity, "options": board.target_options(db, entity) if entity else []},
    )


@router.post("/new")
def create(
    db: DB,
    category: str = Form("question"),
    title: str = Form(""),
    body: str = Form(""),
    entity: str = Form(""),
    entity_id: str = Form(""),
    depts: list[str] = Form([]),
    attachments: list[UploadFile] | None = File(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _internal(auth)
    eid = int(entity_id) if entity_id.strip().isdigit() else None
    if entity and eid is None:
        raise BusinessError("대상을 목록에서 골라 주세요.")
    post = board.create_post(
        db,
        category=category,
        title=title,
        body=body,
        entity=entity or None,
        entity_id=eid,
        depts=depts,
        uploads=_uploads(attachments),
    )
    return flash_redirect(f"/board/{post.id}", "board_posted")


@router.post("/quick")
def quick(
    request: Request,
    db: DB,
    entity: str = Form(...),
    entity_id: int = Form(...),
    content: str = Form(""),
    depts: list[str] = Form([]),
    attachments: list[UploadFile] | None = File(None),
    next: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """문서 화면에서 바로 남기는 진행 글 (12/28): 사내 누구나, 받는 부서를 고르면 알림."""
    _internal(auth)
    post = board.quick_post(
        db, entity, entity_id, content, uploads=_uploads(attachments), depts=depts
    )
    url = next if next.startswith("/") and not next.startswith("//") else board.target_url(post)
    url = (url or f"/board/{post.id}").split("#")[0]
    sep = "&" if "?" in url else "?"
    return redirect(request, f"{url}{sep}msg=board_posted#board")  # HX면 #board까지 (12/30)


@router.get("/change/{cr_id}")
def by_change(cr_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    """승인 요청 알림 링크: 그 요청의 게시판 글로."""
    _internal(auth)
    post = hooks.post_for(db, cr_id)
    if post is None:
        cr = changes.get(db, cr_id)
        url = f"/sales/orders/{cr.order_id}" if cr.order_id else "/board?category=change"
        return RedirectResponse(url, status_code=303)
    return RedirectResponse(f"/board/{post.id}", status_code=303)


@router.get("/{post_id}")
def detail(
    request: Request, post_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    _internal(auth)
    post = board.get(db, post_id)
    cr = changes.get(db, post.change_request_id) if post.change_request_id else None
    ctx: dict[str, Any] = {
        "page_title": post.title,
        "post": post,
        "cr": cr,
        "can_edit": board.can_edit(post, auth.user_id),
        "can_close": board.can_close(db, post, auth.user_id),
        "can_reopen": post.status in ("done", "cancelled") and post.change_request_id is None,
        **_labels(),
    }
    if cr is not None:
        ctx |= {
            "cr_kinds": changes.KIND,
            "cr_statuses": changes.STATUS,
            "cr_chips": changes.STATUS_CHIP,
            "may_decide": cr.status == "pending"
            and auth.can(changes.approver_perm(cr))
            and changes.may_decide(db, cr, auth.user_id, auth.permissions),
            "may_withdraw": cr.status == "pending" and cr.created_by == auth.user_id,
            "deciders": board.names(db, changes.deciders(db, cr)) if cr.status == "pending" else {},
        }
    return render(templates, request, "board/detail.html", ctx)


@router.post("/{post_id}/reply")
def add_reply(
    post_id: int,
    db: DB,
    body: str = Form(""),
    attachments: list[UploadFile] | None = File(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _internal(auth)
    post = board.get(db, post_id)
    rp = board.reply(db, post, body, _uploads(attachments))
    return RedirectResponse(f"/board/{post.id}?msg=board_replied#r{rp.id}", status_code=303)


@router.post("/{post_id}/edit")
def edit_post(
    post_id: int,
    db: DB,
    title: str = Form(""),
    body: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _internal(auth)
    board.edit(db, board.get(db, post_id), title, body)
    return flash_redirect(f"/board/{post_id}", "saved")


@router.post("/{post_id}/status")
def set_status(
    post_id: int,
    db: DB,
    status: str = Form(""),
    note: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _internal(auth)
    board.set_status(db, board.get(db, post_id), status, note)
    return flash_redirect(f"/board/{post_id}", "saved")


@router.post("/{post_id}/decide")
def decide(
    post_id: int,
    db: DB,
    action: str = Form(""),
    note: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """승인 요청 글에서 승인·반려(승인할 사람)·철회(요청한 사람) (12/25 결정 Q2)."""
    _internal(auth)
    post = board.get(db, post_id)
    if post.change_request_id is None:
        raise NotFoundError("승인 요청 글이 아니에요.")
    cr = changes.get(db, post.change_request_id)
    if action == "withdraw":
        changes.withdraw(db, cr)
        return flash_redirect(f"/board/{post_id}", "withdrawn")
    if not auth.can(changes.approver_perm(cr)) or not changes.may_decide(
        db, cr, auth.user_id, auth.permissions
    ):
        raise BusinessError(
            "이 요청은 다른 담당자가 승인해요.", "공정 조정은 품목을 등록한 영업이 승인해요."
        )
    if action == "approve":
        changes.approve(db, cr, note)
        return flash_redirect(f"/board/{post_id}", "change_approved")
    if action == "reject":
        changes.reject(db, cr, note)
        return flash_redirect(f"/board/{post_id}", "change_rejected")
    raise BusinessError("처리를 골라 주세요.")


@router.get("/files/{file_id}")
def download(file_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    _internal(auth)
    bf = db.get(BoardFile, file_id)
    if bf is None:
        raise NotFoundError("첨부를 찾을 수 없어요.")
    obj, fh = files.open_for_download(db, bf.file_id, purpose=f"게시판 {bf.post_id}")
    return StreamingResponse(
        fh,
        media_type=obj.content_type or "application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(obj.original_name)}"},
    )
