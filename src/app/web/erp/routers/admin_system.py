"""시스템 관리 › 시스템 현황 · 오류 기록 (12/23 묶음 3).

기준: plan/old/관리자·시스템 운영·BI 검토와 개발 일정.md 5.2

- 시스템 현황: 매일 아침 한 번 보는 화면. 자동 작업·생산 확정·오류·백업·디스크·접속·버전.
- 오류 기록: 같은 오류를 묶어 보고, 오류 번호(E123)로 바로 찾는다.
배포·재시작·복구·SQL 실행은 화면에 넣지 않는다 (서버 명령과 문서로만).
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import clock, system
from app.core.auth.models import AppUser
from app.core.auth.permissions import ADMIN_AUDIT, ADMIN_SYSTEM
from app.core.auth.service import AuthInfo
from app.core.errorlog import SOURCES, ErrorLog, parse_number
from app.core.errors import NotFoundError
from app.domain.masterdata.models import Partner
from app.web.erp.templating import templates
from app.web.shared.auth import require
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/admin")
PAGE = 50
STATE_TONE = {"ok": "green", "warn": "red", "info": "grey"}
STATE_LABEL = {"ok": "정상", "warn": "주의", "info": "참고"}


@router.get("/system", response_class=HTMLResponse)
def system_page(
    request: Request, db: DB, _auth: AuthInfo = Depends(require(ADMIN_SYSTEM))
) -> Response:
    status = system.check(db)
    return render(
        templates,
        request,
        "admin/system.html",
        {
            "page_title": "시스템 현황",
            "s": status,
            "now": clock.now(),
            "tone": STATE_TONE,
            "state_label": STATE_LABEL,
            "human_bytes": system.human_bytes,
        },
    )


# ================================================================ 오류 기록


@dataclass
class ErrorQuery:
    start: date | None
    end: date | None
    source: str
    q: str

    def params(self) -> dict[str, str]:
        return {
            "start": self.start.isoformat() if self.start else "",
            "end": self.end.isoformat() if self.end else "",
            "source": self.source,
            "q": self.q,
        }


def _date(v: str) -> date | None:
    try:
        return date.fromisoformat(v) if v else None
    except ValueError:
        return None


@dataclass
class Group:
    fingerprint: str
    count: int
    first_at: datetime
    last_at: datetime
    last: ErrorLog
    users: int


def _groups(db: Session, f: ErrorQuery) -> list[Group]:
    tz = clock.local_tz()
    conds: list[Any] = []
    if f.start:
        conds.append(ErrorLog.occurred_at >= datetime.combine(f.start, time.min, tz))
    if f.end:
        conds.append(
            ErrorLog.occurred_at < datetime.combine(f.end + timedelta(days=1), time.min, tz)
        )
    if f.source:
        conds.append(ErrorLog.source == f.source)
    if f.q:
        like = f"%{f.q}%"
        conds.append(
            ErrorLog.exc_type.ilike(like)
            | ErrorLog.message.ilike(like)
            | ErrorLog.path.ilike(like)
            | ErrorLog.route.ilike(like)
            | ErrorLog.task.ilike(like)
            | ErrorLog.where.ilike(like)
        )
    rows = db.execute(
        select(
            ErrorLog.fingerprint,
            func.count(),
            func.min(ErrorLog.occurred_at),
            func.max(ErrorLog.occurred_at),
            func.max(ErrorLog.id),
            func.count(func.distinct(ErrorLog.user_id)),
        )
        .where(*conds)
        .group_by(ErrorLog.fingerprint)
        .order_by(func.max(ErrorLog.occurred_at).desc())
        .limit(PAGE * 4)
    ).all()
    last = {
        e.id: e for e in db.scalars(select(ErrorLog).where(ErrorLog.id.in_([r[4] for r in rows])))
    }
    return [Group(r[0], r[1], r[2], r[3], last[r[4]], r[5]) for r in rows]


@router.get("/errors", response_class=HTMLResponse)
def errors_page(
    request: Request,
    db: DB,
    start: str = "",
    end: str = "",
    source: str = "",
    q: str = "",
    _auth: AuthInfo = Depends(require(ADMIN_SYSTEM)),
) -> Response:
    q = q.strip()
    error_id = parse_number(q) if q[:1] in ("E", "e") or q.isdigit() else None
    if (
        error_id is not None
        and db.get(ErrorLog, error_id) is not None
        and request.headers.get("HX-Target") != "results"
    ):
        return RedirectResponse(f"/admin/errors/{error_id}", status_code=303)
    f = ErrorQuery(
        start=_date(start) if start or end or q else clock.today() - timedelta(days=30),
        end=_date(end),
        source=source if source in SOURCES else "",
        q="" if error_id is not None else q,
    )
    groups = _groups(db, f)
    exact = db.get(ErrorLog, error_id) if error_id is not None else None
    return render(
        templates,
        request,
        "admin/errors.html",
        {
            "page_title": "오류 기록",
            "f": f,
            "sources": SOURCES,
            "groups": groups,
            "exact": exact,
            "qs": urlencode(f.params()),
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


def _who(db: Session, e: ErrorLog) -> str:
    if e.user_id is None:
        return "로그인 전" if e.source != "worker" else "자동 작업"
    u = db.get(AppUser, e.user_id)
    name = f"{u.name} ({u.login})" if u else f"#{e.user_id}"
    if e.partner_id:
        p = db.get(Partner, e.partner_id)
        name += f" · {p.name}" if p else ""
    return name


@router.get("/errors/{error_id}", response_class=HTMLResponse)
def error_detail(
    request: Request, error_id: int, db: DB, auth: AuthInfo = Depends(require(ADMIN_SYSTEM))
) -> Response:
    e = db.get(ErrorLog, error_id)
    if e is None:
        raise NotFoundError("오류 기록이 없어요.", "보관 기간이 지나 지워졌을 수 있어요.")
    same = list(
        db.scalars(
            select(ErrorLog)
            .where(ErrorLog.fingerprint == e.fingerprint)
            .order_by(ErrorLog.id.desc())
            .limit(30)
        )
    )
    total = db.scalar(select(func.count()).where(ErrorLog.fingerprint == e.fingerprint)) or 0
    users = {x.id: _who(db, x) for x in [e, *same]}
    audit_url = None
    if e.user_id and auth.can(ADMIN_AUDIT):
        day = e.occurred_at.astimezone(clock.local_tz()).date().isoformat()
        u = db.get(AppUser, e.user_id)
        audit_url = "/admin/audit?" + urlencode(
            {"start": day, "end": day, "who": u.login if u else ""}
        )
    return render(
        templates,
        request,
        "admin/error_detail.html",
        {
            "page_title": f"오류 {e.number}",
            "e": e,
            "same": same,
            "total": total,
            "users": users,
            "sources": SOURCES,
            "audit_url": audit_url,
        },
    )
