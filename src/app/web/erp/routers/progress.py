"""전사 진행 현황 (12/18): 로그인 첫 화면. 사내 전 사용자가 보고, 같은 화면에서 기록·알림을 남긴다.

- 목록: 고객으로 묶은 고객 발주 건(고객 발주 전이면 견적·디자인 의뢰 건)과 칸 7개.
- 상세 패널: 진행 단계, 지금 차례, 이어진 문서, 진행 기록(이어진 문서 기록을 합침) + 쓰기.
- 쓰기는 그 줄의 문서(고객 발주·견적·의뢰)에 남고, 고른 부서·사람에게 ERP 안 알림을 보낸다.
"""

import json
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from sqlalchemy import select

from app.core import activity, files, notify
from app.core.auth.service import AuthInfo
from app.core.errors import NotFoundError
from app.domain.board import service as board_svc
from app.domain.masterdata.models import Customer
from app.domain.progress import service as svc
from app.web.erp.routers.activity import TARGETS
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/progress")


def _filter(
    q: str | None,
    customer: str | None,
    owner: str | None,
    dept: str | None,
    blocked: str | None,
    show: str | None,
    auth: AuthInfo,
) -> svc.Filter:
    mine = owner == "me"
    return svc.Filter(
        q=(q or "").strip(),
        customer_id=int(customer) if customer and customer.isdigit() else None,
        owner_id=auth.user_id if mine else (int(owner) if owner and owner.isdigit() else None),
        dept=dept if dept in svc.DEPTS or dept == "mine" else "",
        blocked=blocked == "1",
        show=show if show in svc.SHOW_LABEL else "close",  # type: ignore[arg-type]
    )


@router.get("", response_class=HTMLResponse)
def board(
    request: Request,
    db: DB,
    q: str | None = None,
    customer: str | None = None,
    owner: str | None = None,
    dept: str | None = None,
    blocked: str | None = None,
    show: str | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    f = _filter(q, customer, owner, dept, blocked, show, auth)
    mine = svc.my_depts(auth.can)
    if f.dept == "mine":
        # 내 부서 차례: 내가 맡은 부서 중 하나라도 차례인 줄
        f.dept = ""
        rows = [r for r in svc.board(db, f) if set(r.now_depts) & set(mine)]
        f.dept = "mine"
    else:
        rows = svc.board(db, f)
    return render(
        templates,
        request,
        "progress/board.html",
        {
            "page_title": "진행 현황",
            "groups": svc.by_customer(rows),
            "sum": svc.summary(rows),
            "f": f,
            "owner": owner or "",
            "stages": svc.STAGES,
            "depts": svc.DEPTS,
            "my_depts": mine,
            "show_labels": svc.SHOW_LABEL,
            "customers": list(
                db.scalars(
                    select(Customer).where(Customer.is_active.is_(True)).order_by(Customer.name)
                )
            ),
            # 영업 담당 = 영업 권한자, 고르면 그 사람이 작성한 건 (12/18)
            "reps": (reps := svc.sales_reps(db)),
            "is_rep": any(u.id == auth.user_id for u in reps),
            "kind_label": svc.KIND_LABEL,
            "state_label": svc.STATE_LABEL,
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


def _row(db: DB, key: str) -> svc.Row:
    kind, _, num = key.partition("-")
    row = svc.get_row(db, kind, int(num)) if num.isdigit() else None
    if row is None:
        raise NotFoundError("없는 진행 건이에요.")
    return row


def _ctx(db: DB, row: svc.Row, auth: AuthInfo) -> dict:
    docs = svc.related_docs(db, row)
    return {
        "page_title": f"{row.customer.name} · {row.code}",
        "row": row,
        "docs": docs,
        "logs": svc.merged_logs(db, docs),
        # 문서 화면 권한이 있어야 링크로 연다 (진행 현황은 누구나 본다)
        "can_open": {ent: any(auth.can(p) for p in t.perms) for ent, t in TARGETS.items()},
        "depts": svc.DEPTS,
        "users": svc.internal_users(db),
        "kind_label": svc.KIND_LABEL,
        "state_label": svc.STATE_LABEL,
    }


@router.get("/{key}", response_class=HTMLResponse)
def detail(request: Request, key: str, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    """한 줄 상세 (오른쪽 패널). key = order-12 / quote-5 / request-3."""
    row = _row(db, key)
    return render(templates, request, "progress/detail.html", _ctx(db, row, auth))


@router.post("/{key}/log", response_class=HTMLResponse)
def add_log(
    request: Request,
    key: str,
    db: DB,
    content: str = Form(""),
    to: list[str] = Form([]),
    file: UploadFile | None = File(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """진행 현황에서 남기는 기록: 그 줄의 문서(고객 발주·견적·의뢰)에 남기고, 고른 곳에 알린다."""
    row = _row(db, key)
    doc = svc.main_doc(row)
    uploads = [(file.file, file.filename, file.content_type)] if file and file.filename else []
    toast = "게시판에 남겼어요."
    # 12/28 게시판 통합: 진행 글은 그 문서의 게시판에 남는다 (알림은 여기서 고른 곳에)
    board_svc.quick_post(db, doc.__tablename__, doc.id, content, uploads=uploads)
    targets = [t for t in to if t]
    user_ids = [u for u in svc.recipients(db, targets) if u != auth.user_id]
    if user_ids:
        notify.notify(
            db,
            "progress_note",
            f"[진행 현황] {row.customer.name} {row.code}",
            body=content.strip()[:500],
            link=f"/progress?panel={row.url}",
            entity=doc.__tablename__,
            entity_id=doc.id,
            user_ids=user_ids,
        )
        toast = f"게시판에 남기고 {len(user_ids)}명에게 알렸어요."
    db.flush()
    resp = templates.TemplateResponse(request, "progress/_log.html", _ctx(db, row, auth))
    resp.headers["HX-Trigger"] = _toast_header(toast)
    return resp


def _toast_header(message: str) -> str:
    return json.dumps({"toast": {"message": message}})


@router.get("/{key}/files/{log_id}")
def download(key: str, log_id: int, db: DB, _auth: AuthInfo = Depends(current_auth)) -> Response:
    """진행 기록 첨부 받기 (12/18): 진행 현황은 사내 전 사용자가 보므로, 이 줄에 이어진 문서의
    기록이면 그 문서 권한 없이도 받는다."""
    row = _row(db, key)
    log = db.get(activity.ActivityLog, log_id)
    docs = {(d.entity, d.id) for d in svc.related_docs(db, row)}
    if log is None or log.file_id is None or (log.entity, log.entity_id) not in docs:
        raise NotFoundError("진행 기록 파일이 없어요.")
    obj, fh = files.open_for_download(db, log.file_id, purpose=f"진행 현황 {row.code}")
    return StreamingResponse(
        fh,
        media_type=obj.content_type or "application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(obj.original_name)}"},
    )
