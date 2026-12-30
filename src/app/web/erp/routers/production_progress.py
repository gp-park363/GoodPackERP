"""생산 › 진행 현황 (12/23): 전사 진행 현황과 같은 모양으로, 생산으로 내려온 Job을
공정 순서대로 본다. 줄마다 제품 박스 규격·인쇄와 공정 비고를 같이 보이고,
줄을 누르면 오른쪽 패널에서 공정별 상태·계획·실적·비고(수정)와 Job 기록을 본다."""

import json

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select

from app.core import notify
from app.core.auth import permissions
from app.core.auth.service import AuthInfo, ForbiddenError, user_permissions
from app.core.errors import NotFoundError
from app.domain.board import service as board_svc
from app.domain.masterdata.models import Customer, Process
from app.domain.masterdata.service import item_brief
from app.domain.production import permissions as perm
from app.domain.production import progress as svc
from app.domain.production import rules
from app.domain.production.models import Job, WorkOrder
from app.domain.progress import service as company
from app.web.erp.routers.masters import require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/production/progress")

VIEW_PERMS = (perm.JOB_VIEW, perm.FLOOR_VIEW)


@router.get("", response_class=HTMLResponse)
def board(
    request: Request,
    db: DB,
    q: str | None = None,
    customer: str | None = None,
    process: str | None = None,
    blocked: str | None = None,
    sort: str | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, *VIEW_PERMS)
    processes = _processes(db)
    codes = {p.code for p in processes}
    f = svc.Filter(
        q=(q or "").strip(),
        customer_id=int(customer) if customer and customer.isdigit() else None,
        process=process if process in codes else "",
        blocked=blocked == "1",
        sort=sort if sort in svc.SORTS else "due",
    )
    rows = svc.board(db, f)
    # 공정 필터 숫자는 공정 조건을 빼고 센다 (다른 공정을 골라도 숫자가 그대로)
    counts = svc.process_counts(svc.board(db, svc.Filter(f.q, f.customer_id, "", f.blocked)))
    return render(
        templates,
        request,
        "production/progress.html",
        {
            "page_title": "진행 현황",
            "rows": rows,
            "groups": svc.by_customer(rows) if f.sort == "customer" else None,
            "sum": svc.summary(rows),
            "f": f,
            "sorts": svc.SORTS,
            "processes": processes,
            "counts": counts,
            "customers": list(
                db.scalars(
                    select(Customer).where(Customer.is_active.is_(True)).order_by(Customer.name)
                )
            ),
            "state_label": svc.STATE_LABEL,
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


def _processes(db: DB) -> list[Process]:
    return list(
        db.scalars(
            select(Process)
            .where(Process.is_active.is_(True))
            .order_by(Process.sort_order, Process.code)
        )
    )


def _job(db: DB, job_id: int) -> Job:
    job = db.get(Job, job_id)
    if job is None:
        raise NotFoundError("Job을 찾을 수 없어요.")
    return job


def _ctx(db: DB, job: Job, auth: AuthInfo) -> dict:
    row = svc.row_of(db, job)
    return {
        "page_title": job.code,
        "row": row,
        "job": job,
        "briefs": [(s, item_brief(db, s.item)) for s in row.specs],
        "logs": company.merged_logs(
            db, [company.Doc("job", job.id, job.code, "Job", f"/production/jobs/{job.id}")]
        ),
        "can_note": auth.can(perm.PLAN_EDIT),
        "depts": company.DEPTS,
        "users": company.internal_users(db),
        "state_label": svc.STATE_LABEL,
        "state_chip": svc.STATE_CHIP,
        "rules": rules,
        "note_max": svc.NOTE_MAX,
    }


@router.get("/{job_id}", response_class=HTMLResponse)
def detail(
    request: Request, job_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """Job 한 줄 상세 (오른쪽 패널)."""
    require_perm(auth, *VIEW_PERMS)
    return render(
        templates, request, "production/progress_detail.html", _ctx(db, _job(db, job_id), auth)
    )


def _toast(message: str) -> str:
    return json.dumps({"toast": {"message": message}})


@router.post("/{job_id}/wo/{wo_id}/note", response_class=HTMLResponse)
def save_note(
    request: Request,
    job_id: int,
    wo_id: int,
    db: DB,
    note: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """작업지시 비고 (생산관리, 작업계획 권한). 공정 표만 다시 그린다."""
    if not auth.can(perm.PLAN_EDIT):
        raise ForbiddenError()
    job = _job(db, job_id)
    wo = db.get(WorkOrder, wo_id)
    if wo is None:
        raise NotFoundError("작업지시를 찾을 수 없어요.")
    svc.set_note(db, job, wo, note)
    db.flush()
    resp = templates.TemplateResponse(
        request, "production/_progress_steps.html", _ctx(db, job, auth)
    )
    resp.headers["HX-Trigger"] = _toast(f"{wo.process.name} 비고를 저장했어요.")
    return resp


@router.post("/{job_id}/log", response_class=HTMLResponse)
def add_log(
    request: Request,
    job_id: int,
    db: DB,
    content: str = Form(""),
    to: list[str] = Form([]),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """Job 진행 기록: Job에 남기고, 고른 부서·사람에게 ERP 안 알림."""
    require_perm(auth, *VIEW_PERMS)
    job = _job(db, job_id)
    # 12/28 게시판 통합: Job 게시판에 남는다 (알림은 여기서 고른 곳에)
    board_svc.quick_post(db, "job", job.id, content)
    toast = "게시판에 남겼어요."
    user_ids = [u for u in company.recipients(db, [t for t in to if t]) if u != auth.user_id]
    # 생산 진행 현황을 못 여는 사람(출하·경리 등)은 전사 진행 현황의 그 고객 발주로 (12/23)
    can_open = [
        u for u in user_ids if any(permissions.has(user_permissions(db, u), c) for c in VIEW_PERMS)
    ]
    others = [u for u in user_ids if u not in can_open]
    for ids, link in (
        (can_open, f"/production/progress?panel=/production/progress/{job.id}"),
        (others, f"/progress?panel=/progress/order-{job.order_id}"),
    ):
        if ids:
            notify.notify(
                db,
                "progress_note",
                f"[생산 진행] {job.order.customer.name} {job.code}",
                body=content.strip()[:500],
                link=link,
                entity="job",
                entity_id=job.id,
                user_ids=ids,
            )
        toast = f"게시판에 남기고 {len(user_ids)}명에게 알렸어요."
    db.flush()
    resp = templates.TemplateResponse(request, "production/_progress_log.html", _ctx(db, job, auth))
    resp.headers["HX-Trigger"] = _toast(toast)
    return resp
