"""인쇄 계획 보드·소부 작업 목록·작업지시 (설계서 11장, 개발 계획 M4).

보드는 드래그(SortableJS)로 편성한다. 드래그가 끝나면 HTMX로 보드 전체를 다시 그린다.
편성 오류(판배열 미완료 등)는 보드를 원래대로 다시 그리고 빨간 토스트로 알린다.
"""

from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock
from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.domain.material import rules as mat_rules
from app.domain.production import permissions as perm
from app.domain.production import planning, rules
from app.domain.production.models import Job, PrintPlan, WorkOrder
from app.domain.sales import permissions as sales_perm
from app.web.erp.routers.masters import flash_redirect, require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB, form_dict
from app.web.shared.templating import render

router = APIRouter(prefix="/production")

DAYS = 5


def _wo(db: Session, wo_id: int) -> WorkOrder:
    wo = db.get(WorkOrder, wo_id)
    if wo is None:
        raise NotFoundError("작업지시를 찾을 수 없어요.")
    return wo


def _start(start: str | None) -> date:
    try:
        return date.fromisoformat(start) if start else clock.today()
    except ValueError:
        return clock.today()


def _board(
    request: Request,
    db: Session,
    auth: AuthInfo,
    start: date,
    *,
    toast: str | None = None,
    tone: str | None = None,
) -> Response:
    b = planning.board(db, start, DAYS)
    return render(
        templates,
        request,
        "production/plan.html",
        {
            "page_title": "인쇄 계획",
            "b": b,
            "start": start,
            "prev": start - timedelta(days=DAYS),
            "next": start + timedelta(days=DAYS),
            "today": clock.today(),
            "rules": rules,
            "can_edit": auth.can(perm.PLAN_EDIT),
            "to_confirm": db.scalar(
                select(PrintPlan.id)
                .where(PrintPlan.status == "planned", PrintPlan.plan_date <= b.confirm_until)
                .limit(1)
            )
            is not None,
        },
        block="board" if request.headers.get("HX-Target") == "board" else "content",
        toast=toast,
        toast_tone=tone,
    )


@router.get("/plan")
def plan_board(
    request: Request, db: DB, start: str | None = None, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.JOB_VIEW)
    return _board(request, db, auth, _start(start))


@router.post("/plan/place")
def place(
    request: Request,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.PLAN_EDIT)
    start = _start(data.get("start"))
    sp = db.begin_nested()  # 편성 오류면 이 드래그만 되돌리고 보드를 다시 그린다
    try:
        wo = _wo(db, int(data.get("wo_id") or 0))
        if data.get("pool"):
            planning.unplace(db, wo)
            sp.commit()
            return _board(request, db, auth, start, toast=f"{wo.code} 편성을 뺐어요")
        idx = str(data.get("index") or "")
        warnings = planning.place(
            db,
            wo,
            int(data.get("equipment_id") or 0),
            date.fromisoformat(str(data.get("plan_date"))),
            int(idx) if idx.isdigit() else None,
        )
        sp.commit()
    except (BusinessError, ValueError) as e:
        sp.rollback()
        msg = e.display() if isinstance(e, BusinessError) else "편성 정보가 맞지 않아요."
        return _board(request, db, auth, start, toast=msg, tone="error")
    if warnings:
        return _board(request, db, auth, start, toast="편성했어요. 확인: " + ", ".join(warnings))
    return _board(request, db, auth, start, toast="편성했어요")


@router.post("/plan/confirm")
def confirm(
    request: Request,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.PLAN_EDIT)
    n, skipped = planning.confirm(db)
    msg = f"{n}건 확정했어요. 소부 목록에 올라가요" if n else "확정할 계획이 없어요"
    if skipped:
        msg += f" (건너뜀: {'; '.join(skipped)})"
    return _board(request, db, auth, _start(data.get("start")), toast=msg)


# ================================================================ 소부 작업 목록 (태블릿)


@router.get("/plates")
def plates(
    request: Request, db: DB, preview: bool = False, auth: AuthInfo = Depends(current_auth)
) -> Response:
    # 소부 작업 = 디자인 › 출력 (12/16, 출력실). 소부 처리 권한으로도 연다
    require_perm(auth, sales_perm.DESIGN_VIEW, perm.PLATE_EDIT)
    return render(
        templates,
        request,
        "production/plates.html",
        {
            "page_title": "소부 작업 목록",
            "rows": planning.plate_list(db, preview=preview),
            "preview": preview,
            "rules": rules,
            "now": clock.now(),
            "needs_film": planning.needs_film,
            "can_edit": auth.can(perm.PLATE_EDIT),
        },
    )


@router.post("/plates/{wo_id}")
def plate_status(
    wo_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    status = str(data.get("status") or "")
    if status == "remake":  # 재소부 요청: 현장도 (Job 화면에서) → Job 화면으로 돌아간다
        require_perm(auth, perm.PLATE_REMAKE, perm.PLATE_EDIT)
    else:
        require_perm(auth, perm.PLATE_EDIT)
    wo = _wo(db, wo_id)
    planning.set_plate_status(
        db,
        wo,
        status,
        (data.get("note") or "").strip() or None,
        int(data["plates"]) if str(data.get("plates") or "").isdigit() else None,
    )
    if status == "remake":
        return flash_redirect(f"/production/jobs/{wo.job_id}", "saved")
    return flash_redirect("/production/plates", "saved")


@router.post("/plates/{wo_id}/film")
def plate_film(wo_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    """PS판 필름 출력 완료 (v1.4 3.10)."""
    require_perm(auth, perm.PLATE_EDIT)
    planning.film_done(db, _wo(db, wo_id))
    return flash_redirect("/production/plates", "saved")


# ================================================================ 작업지시


@router.get("/work-orders")
def work_orders(
    request: Request,
    db: DB,
    process: str | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.JOB_VIEW)
    stmt = (
        select(WorkOrder)
        .join(Job)
        .where(Job.status.notin_(("split", "closed")), WorkOrder.status != "cancelled")
    )
    if process:
        stmt = stmt.where(WorkOrder.process_code == process)
    wos = list(db.scalars(stmt.order_by(Job.due_date.nulls_last(), WorkOrder.code)).unique())
    jobs = {w.job_id: db.get(Job, w.job_id) for w in wos}
    return render(
        templates,
        request,
        "production/work_orders.html",
        {
            "page_title": "작업지시",
            "wos": wos,
            "jobs": jobs,
            "unmet": {w.id: planning.start_conditions(db, w) for w in wos},
            "plans": {
                p.work_order_id: p
                for p in db.scalars(
                    select(PrintPlan).where(PrintPlan.work_order_id.in_([w.id for w in wos]))
                ).unique()
            },
            "process": process or "",
            "processes": sorted({(w.process_code, w.process.name) for w in wos}),
            "rules": rules,
        },
    )


@router.get("/jobs/{job_id}/print")
def print_job(
    request: Request, job_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """작업지시서 출력: Job 하나의 작업지시 전체 (브라우저 인쇄)."""
    require_perm(auth, perm.JOB_VIEW)
    job = db.get(Job, job_id)
    if job is None:
        raise NotFoundError("Job을 찾을 수 없어요.")
    printing = planning.wo_of(job, planning.PRINT)
    plan = (
        db.scalar(select(PrintPlan).where(PrintPlan.work_order_id == printing.id))
        if printing
        else None
    )
    return templates.TemplateResponse(
        request,
        "production/print.html",
        {
            "job": job,
            "plan": plan,
            "unmet": {w.id: planning.start_conditions(db, w) for w in job.work_orders},
            "rules": rules,
            "mat_rules": mat_rules,
            "printed_at": clock.now(),
        },
    )
