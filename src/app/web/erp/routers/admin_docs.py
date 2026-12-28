"""관리 › 문서 조회 · 기록 조회 (12/21, plan/old/관리자·시스템 운영·BI 검토와 개발 일정.md 4.4·5.2).

- 문서 조회: 번호·이름으로 찾아 상태·멈춘 이유·담당·이어진 문서·이력을 보고, 답변을 기록으로 남긴다.
- 기록 조회: 감사 기록과 파일 내려받기를 사람·기간·대상·동작으로 찾고 엑셀로 받는다.
"""

import io
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font
from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session

from app.core import audit, clock, notify
from app.core.audit import AuditLog
from app.core.auth.models import AppUser
from app.core.auth.permissions import ADMIN_AUDIT, ADMIN_DOCS, ADMIN_REVERT
from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.core.files import FileDownloadLog, FileObject
from app.domain.board import service as board
from app.domain.masterdata.models import Partner
from app.domain.progress import docs as svc
from app.domain.progress import revert
from app.domain.progress import service as pg
from app.web.erp import audit_view
from app.web.erp.routers.masters import flash_redirect
from app.web.erp.templating import templates
from app.web.shared.auth import require
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/admin")

# ================================================================ 문서 조회


@router.get("/docs", response_class=HTMLResponse)
def docs_page(
    request: Request,
    db: DB,
    q: str = "",
    kind: str = "",
    _auth: AuthInfo = Depends(require(ADMIN_DOCS)),
) -> Response:
    q = q.strip()
    kind = kind if kind in svc.KINDS else ""
    found = svc.search(db, q, kind)
    if found.exact is not None and request.headers.get("HX-Target") != "results":
        # 번호가 정확히 맞으면 바로 그 문서 (엔터로 찾을 때만, 입력 중에는 목록)
        return RedirectResponse(found.exact.admin_url, status_code=303)
    return render(
        templates,
        request,
        "admin/docs.html",
        {"page_title": "문서 조회", "q": q, "kind": kind, "kinds": svc.KINDS, "found": found},
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


def _doc(db: Session, key: str) -> svc.Doc:
    doc = svc.get(db, key)
    if doc is None:
        raise NotFoundError("없는 문서예요.")
    return doc


@router.get("/docs/{key}", response_class=HTMLResponse)
def doc_page(
    request: Request, key: str, db: DB, auth: AuthInfo = Depends(require(ADMIN_DOCS))
) -> Response:
    doc = _doc(db, key)
    rows, total = svc.rows_of(db, doc)
    target = svc.note_target(db, doc)
    return render(
        templates,
        request,
        "admin/doc_detail.html",
        {
            "page_title": f"{doc.kind.label} {doc.code}",
            "doc": doc,
            "since": svc.since(db, doc),
            "needs": svc.needs(db, doc, rows),
            "waiting": svc.release_waiting(doc.obj) if doc.entity == "sales_order" else [],
            "rows": rows,
            "row_total": total,
            "docs": svc.related(db, doc, rows),
            "history": svc.history(db, doc),
            "av": audit_view,
            "note_to": svc.doc_of(db, target.__tablename__, target) if target is not None else None,
            "can_open": any(auth.can(p) for p in doc.kind.perms),
            "can_audit": auth.can(ADMIN_AUDIT),
            "can_revert": auth.can(ADMIN_REVERT),
            "reverts": revert.options(db, doc),
            "depts": pg.DEPTS,
            "users": pg.internal_users(db),
            "kind_label": pg.KIND_LABEL,
            "state_label": pg.STATE_LABEL,
        },
    )


@router.post("/docs/{key}/log")
def add_note(
    key: str,
    db: DB,
    content: str = Form(""),
    to: str = Form(""),
    auth: AuthInfo = Depends(require(ADMIN_DOCS)),
) -> Response:
    """문의 답변을 문서의 진행 기록으로 남기고, 고른 곳에 알린다."""
    doc = _doc(db, key)
    target = svc.note_target(db, doc)
    if target is None:
        raise BusinessError("이 문서에는 진행 기록을 남길 수 없어요.")
    board.quick_post(db, target.__tablename__, target.id, content)  # 12/28 게시판 통합
    users = [u for u in pg.recipients(db, [to] if to else []) if u != auth.user_id]
    if users:
        rows, _ = svc.rows_of(db, doc)
        link = f"/progress?panel={rows[0].url}" if rows else doc.url  # 누구나 볼 수 있는 진행 현황
        notify.notify(
            db,
            "progress_note",
            f"[문서 조회] {doc.party} {doc.code}".replace("  ", " "),
            body=content.strip()[:500],
            link=link,
            entity=target.__tablename__,
            entity_id=target.id,
            user_ids=users,
        )
    return flash_redirect(f"/admin/docs/{key}", "activity_log")


@router.post("/docs/{key}/revert/{action}")
def revert_doc(
    key: str,
    action: str,
    db: DB,
    reason: str = Form(""),
    requester: str = Form(""),
    _auth: AuthInfo = Depends(require(ADMIN_REVERT)),
) -> Response:
    """되돌리기 (관리자 처리, 4.5). 사유·요청한 사람 필수, 막는 이유가 있으면 못 한다."""
    doc = _doc(db, key)
    requester_id = int(requester) if requester.isdigit() and len(requester) <= 18 else None
    revert.run(db, doc, action, reason, requester_id)
    return flash_redirect(f"/admin/docs/{key}", "reverted")


# ================================================================ 기록 조회

SOURCES = {"audit": "변경 기록", "files": "파일 내려받기"}
PAGE = 50
DEFAULT_DAYS = 30
EXPORT_MAX = 10_000


@dataclass
class Query:
    source: str = "audit"
    start: date | None = None
    end: date | None = None
    who: str = ""
    entity: str = ""
    entity_id: int | None = None  # 문서 조회에서 넘어올 때 (그 문서만)
    action: str = ""
    q: str = ""

    def params(self) -> dict[str, str]:
        out = {
            "source": self.source,
            "start": self.start.isoformat() if self.start else "",
            "end": self.end.isoformat() if self.end else "",
            "who": self.who,
            "entity": self.entity,
            "id": str(self.entity_id or ""),
            "action": self.action,
            "q": self.q,
        }
        return out


def _date(v: str | None) -> date | None:
    try:
        return date.fromisoformat(v) if v else None
    except ValueError:
        return None


def audit_query(
    source: str = "audit",
    start: str | None = None,
    end: str | None = None,
    who: str = "",
    entity: str = "",
    id: str = "",
    action: str = "",
    q: str = "",
) -> Query:
    entity_id = int(id) if id.isdigit() and len(id) <= 18 and entity else None
    first = _date(start)
    if start is None and entity_id is None:  # 처음 열 때만 최근 30일, 비우면 전체 기간
        first = clock.today() - timedelta(days=DEFAULT_DAYS)
    return Query(
        source if source in SOURCES else "audit",
        first,
        _date(end),
        who.strip(),
        entity if entity in audit_view.ENTITY else "",
        entity_id,
        action if action in audit_view.ACTION else "",
        q.strip(),
    )


def _midnight(d: date) -> datetime:
    return datetime.combine(d, time.min, clock.local_tz())


def _by_who(stmt: Any, user_col: Any, partner_col: Any, who: str) -> Any:
    if not who:
        return stmt
    users = select(AppUser.id).where(
        or_(
            AppUser.name.icontains(who, autoescape=True),
            AppUser.login.icontains(who, autoescape=True),
        )
    )
    partners = select(Partner.id).where(Partner.name.icontains(who, autoescape=True))
    return stmt.where(or_(user_col.in_(users), partner_col.in_(partners)))


def _statement(f: Query) -> Select[*tuple[Any, ...]]:
    if f.source == "files":
        stmt: Select[*tuple[Any, ...]] = select(FileDownloadLog, FileObject).join(
            FileObject, FileObject.id == FileDownloadLog.file_id
        )
        at = FileDownloadLog.downloaded_at
        stmt = _by_who(stmt, FileDownloadLog.user_id, FileDownloadLog.partner_id, f.who)
        if f.q:
            stmt = stmt.where(
                or_(
                    FileObject.original_name.icontains(f.q, autoescape=True),
                    FileDownloadLog.purpose.icontains(f.q, autoescape=True),
                )
            )
        order = FileDownloadLog.id.desc()
    else:
        stmt = select(AuditLog)
        at = AuditLog.occurred_at
        stmt = _by_who(stmt, AuditLog.actor_user_id, AuditLog.actor_partner_id, f.who)
        if f.entity:
            stmt = stmt.where(AuditLog.entity == f.entity)
        if f.entity_id is not None:
            stmt = stmt.where(AuditLog.entity_id == f.entity_id)
        if f.action:
            stmt = stmt.where(AuditLog.action == f.action)
        if f.q:
            stmt = stmt.where(AuditLog.summary.icontains(f.q, autoescape=True))
        order = AuditLog.id.desc()
    if f.start:
        stmt = stmt.where(at >= _midnight(f.start))
    if f.end:
        stmt = stmt.where(at < _midnight(f.end + timedelta(days=1)))
    return stmt.order_by(order)


@dataclass
class Line:
    at: datetime
    who: str
    ip: str
    what: str  # 대상 / 파일 이름
    action: str  # 동작 / 받은 이유
    summary: str
    changes: list[str]
    doc_url: str | None = None


def _lines(db: Session, f: Query, rows: Iterable[Any]) -> list[Line]:
    if f.source == "files":
        pairs = [(r[0], r[1]) for r in rows]
        users, partners = svc.actor_names(
            db, (d.user_id for d, _ in pairs), (d.partner_id for d, _ in pairs)
        )
        return [
            Line(
                d.downloaded_at,
                _who(users.get(d.user_id or 0), partners.get(d.partner_id or 0)),
                d.ip or "",
                o.original_name,
                d.purpose or "",
                f"{o.size / 1024:,.0f}KB",
                [],
            )
            for d, o in pairs
        ]
    logs = [r[0] for r in rows]
    users, partners = svc.actor_names(
        db, (a.actor_user_id for a in logs), (a.actor_partner_id for a in logs)
    )
    admins = svc.admin_ids(db)
    return [
        Line(
            a.occurred_at,
            _who(users.get(a.actor_user_id or 0), partners.get(a.actor_partner_id or 0))
            + (" (대리 입력)" if a.is_proxy else "")
            + (svc.ADMIN_MARK if a.actor_user_id in admins else ""),
            a.ip or "",
            audit_view.entity_label(a.entity),
            audit_view.action_label(a.entity, a.action),
            a.summary or "",
            audit_view.changes(a),
            f"/admin/docs/{a.entity}-{a.entity_id}"
            if a.entity in svc.KINDS and a.entity_id
            else None,
        )
        for a in logs
    ]


def _who(user: str | None, partner: str | None) -> str:
    if partner:
        return f"{user} ({partner})" if user else partner
    return user or "시스템"


@router.get("/audit", response_class=HTMLResponse)
def audit_page(
    request: Request,
    db: DB,
    page: int = 1,
    f: Query = Depends(audit_query),
    auth: AuthInfo = Depends(require(ADMIN_AUDIT)),
) -> Response:
    stmt = _statement(f)
    total = db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0
    pages = max((total + PAGE - 1) // PAGE, 1)
    page = min(max(page, 1), pages)
    rows = db.execute(stmt.limit(PAGE).offset((page - 1) * PAGE)).all()
    return render(
        templates,
        request,
        "admin/audit.html",
        {
            "page_title": "기록 조회",
            "f": f,
            "sources": SOURCES,
            "entities": audit_view.ENTITY,
            "actions": sorted(audit_view.ACTION.items(), key=lambda x: x[1]),
            "lines": _lines(db, f, rows),
            "total": total,
            "page": page,
            "pages": pages,
            "export_url": f"/admin/audit/export.xlsx?{urlencode(f.params())}",
            "export_max": EXPORT_MAX,
            "can_docs": auth.can(ADMIN_DOCS),
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


def workbook(f: Query, lines: list[Line]) -> bytes:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = SOURCES[f.source]
    head = (
        ["일시", "사람", "파일", "받은 화면", "크기", "IP"]
        if f.source == "files"
        else ["일시", "사람", "대상", "동작", "내용", "바뀐 값", "IP"]
    )
    ws.append(head)
    for c in ws[1]:
        c.font = Font(bold=True)
    for x in lines:
        at = f"{clock.to_local(x.at):%Y-%m-%d %H:%M:%S}"
        cells = [at, x.who, x.what, x.action, x.summary]
        if f.source == "audit":
            cells.append("\n".join(x.changes))
        cells.append(x.ip)
        # 엑셀이 못 받는 글자를 빼고, '='로 시작하는 글이 수식으로 실행되지 않게 글자로 넣는다
        ws.append([ILLEGAL_CHARACTERS_RE.sub("", v)[:32_000] for v in cells])
        for c in ws[ws.max_row]:
            c.data_type = "s"
    for col, width in zip("ABCDEFG", (20, 18, 24, 20, 50, 50, 16), strict=True):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@router.get("/audit/export.xlsx")
def export(
    db: DB,
    f: Query = Depends(audit_query),
    _auth: AuthInfo = Depends(require(ADMIN_AUDIT)),
) -> Response:
    rows = db.execute(_statement(f).limit(EXPORT_MAX)).all()
    data = workbook(f, _lines(db, f, rows))
    cond = ", ".join(f"{k}={v}" for k, v in f.params().items() if v and k != "source")
    audit.record(
        db,
        "export",
        "audit_log",
        summary=f"{SOURCES[f.source]} {len(rows):,}줄" + (f" ({cond})" if cond else ""),
    )
    name = f"{SOURCES[f.source]} {clock.today():%Y%m%d}.xlsx"
    return Response(
        data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"},
    )
