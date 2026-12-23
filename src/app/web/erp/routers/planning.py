"""작업계획·기계 배정·소부 작업 목록·작업지시 (설계서 11장, 개발 계획 M4, 작업계획 12/16).

작업계획 (생산관리): 공정 탭 × 목록. 줄마다 근무조(오늘 야간·내일 주간)·기계(선택)를 고르면
바로 저장하고 목록을 다시 그린다. 다 정하면 [확정]으로 한 번에 확정.
기계 배정 (생산현장 공정 팀장): 확정된 계획을 근무조 × 기계로 묶어 보여 주고 기계·순서를 정한다.
"""

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import clock
from app.core.auth.models import AppUser
from app.core.auth.service import AuthInfo, ForbiddenError
from app.core.errors import BusinessError, NotFoundError
from app.domain.material import rules as mat_rules
from app.domain.production import permissions as perm
from app.domain.production import planning, rules
from app.domain.production.models import Job, WorkOrder, WorkPlan
from app.domain.sales import permissions as sales_perm
from app.web.erp.routers.masters import flash_redirect, require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB, form_dict
from app.web.shared.templating import render

router = APIRouter(prefix="/production")


def _wo(db: Session, wo_id: int) -> WorkOrder:
    wo = db.get(WorkOrder, wo_id)
    if wo is None:
        raise NotFoundError("작업지시를 찾을 수 없어요.")
    return wo


def _proc(db: Session, process: str | None, codes: list[str]) -> str | None:
    if process and process in codes:
        return process
    return codes[0] if codes else None


# ================================================================ 작업계획 (생산관리)


def _plan_page(
    request: Request,
    db: Session,
    auth: AuthInfo,
    process: str | None,
    view: str | None = None,
    *,
    toast: str | None = None,
    tone: str | None = None,
) -> Response:
    today = clock.today()
    procs = planning.plan_processes(db)
    code = _proc(db, process, [p.code for p in procs])
    view = view if view in planning.PLAN_VIEWS else ""
    rows = planning.plan_rows(db, code, today) if code else []
    kinds = {r.wo.id: planning.plan_view(r) for r in rows}
    view_counts = {v: sum(1 for k in kinds.values() if k == v) for v in planning.PLAN_VIEWS}
    view_counts[""] = len(rows)
    slots = planning.slots(today)
    counts = dict(
        db.execute(
            select(WorkOrder.process_code, func.count())
            .select_from(WorkOrder)
            .join(Job)
            .outerjoin(WorkPlan, WorkPlan.work_order_id == WorkOrder.id)
            .where(
                WorkPlan.id.is_(None),
                WorkOrder.process_code != planning.PLATE,
                WorkOrder.is_outsourced.is_(False),
                WorkOrder.status.in_(("waiting", "working")),
                Job.status != "hold",
                planning.job_live(),  # Split 뒤 품목별 공정도 (12/23)
            )
            .group_by(WorkOrder.process_code)
        ).all()
    )
    to_confirm = db.scalar(
        select(func.count()).select_from(WorkPlan).where(WorkPlan.status == "planned")
    )
    loads = {
        s: [r for r in rows if r.plan and (r.plan.plan_date, r.plan.shift) == s] for s in slots
    }
    return render(
        templates,
        request,
        "production/plan.html",
        {
            "page_title": "작업계획",
            "procs": procs,
            "process": code,
            "rows": [r for r in rows if not view or kinds[r.wo.id] == view],
            "all_rows": rows,
            "view": view,
            "views": planning.PLAN_VIEWS,
            "view_counts": view_counts,
            "counts": counts,
            "slots": [
                (d, sh, planning.slot_key(d, sh), planning.slot_label(d, sh, today))
                for d, sh in slots
            ],
            "loads": loads,
            "starts": {s: planning.shift_start(db, code, *s) for s in slots} if code else {},
            "shift_minutes": planning.shift_minutes(db, code) if code else 0,
            "equipments": planning.equipments(db, code) if code else [],
            "to_confirm": to_confirm or 0,
            "today": today,
            "rules": rules,
            "slot_key": planning.slot_key,
            "slot_label": planning.slot_label,
            "can_edit": auth.can(perm.PLAN_EDIT),
        },
        block="list" if request.headers.get("HX-Target") == "plan-list" else "content",
        toast=toast,
        toast_tone=tone,
    )


@router.get("/plan")
def plan_list(
    request: Request,
    db: DB,
    process: str | None = None,
    view: str | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.JOB_VIEW)
    return _plan_page(request, db, auth, process, view)


@router.post("/plan/wo/{wo_id}")
def plan_wo(
    wo_id: int,
    request: Request,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """줄 하나의 근무조·기계 (고르면 바로 저장)."""
    require_perm(auth, perm.PLAN_EDIT)
    sp = db.begin_nested()  # 오류면 이 줄만 되돌리고 목록을 다시 그린다
    wo = _wo(db, wo_id)
    try:
        eq = str(data.get("equipment_id") or "")
        warnings = planning.set_plan(
            db, wo, planning.parse_slot(data.get("slot")), int(eq) if eq.isdigit() else None
        )
        sp.commit()
    except BusinessError as e:
        sp.rollback()
        return _plan_page(
            request, db, auth, wo.process_code, data.get("view"), toast=e.display(), tone="error"
        )
    msg = f"{wo.code} 저장했어요" + (". 확인: " + ", ".join(warnings) if warnings else "")
    return _plan_page(request, db, auth, wo.process_code, data.get("view"), toast=msg)


@router.post("/plan/confirm")
def plan_confirm(
    request: Request,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.PLAN_EDIT)
    n, skipped = planning.confirm(db)
    msg = f"{n}건 확정했어요. 현장 기계 배정·소부 목록에 올라가요" if n else "확정할 계획이 없어요"
    if skipped:
        msg += f" (건너뜀: {'; '.join(skipped)})"
    return _plan_page(request, db, auth, data.get("process"), data.get("view"), toast=msg)


# ================================================================ 기계 배정 (공정 팀장)


def _assignable(db: Session, auth: AuthInfo) -> list[str]:
    """기계·순서를 정할 수 있는 공정: 생산관리(작업계획 권한)는 전부, 공정 팀장은 담당 공정만."""
    if auth.can(perm.PLAN_EDIT):
        return [p.code for p in planning.plan_processes(db)]
    if auth.can(perm.EQUIPMENT_ASSIGN):
        user = db.get(AppUser, auth.user_id)
        return planning.user_processes(user.process_codes if user else None)
    return []


def _assign_page(
    request: Request,
    db: Session,
    auth: AuthInfo,
    process: str | None,
    *,
    toast: str | None = None,
    tone: str | None = None,
) -> Response:
    mine = _assignable(db, auth)
    procs = planning.plan_processes(db)
    shown = [p for p in procs if p.code in mine] if mine else procs  # 조회만이면 전부
    code = _proc(db, process, [p.code for p in shown])
    views = planning.assign_view(db, [code]) if code else []
    return render(
        templates,
        request,
        "production/assign.html",
        {
            "page_title": "기계 배정",
            "procs": shown,
            "process": code,
            "views": views,
            "jobs": {
                p.work_order.job_id: db.get(Job, p.work_order.job_id)
                for v in views
                for g in v.groups
                for p, _, _ in g.rows
            },
            "equipments": planning.equipments(db, code) if code else [],
            "can_edit": code in mine,
            "no_process": auth.can(perm.EQUIPMENT_ASSIGN) and not mine,
            "rules": rules,
        },
        block="list" if request.headers.get("HX-Target") == "assign-list" else "content",
        toast=toast,
        toast_tone=tone,
    )


@router.get("/assign")
def assign_list(
    request: Request, db: DB, process: str | None = None, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.FLOOR_VIEW, perm.JOB_VIEW, perm.EQUIPMENT_ASSIGN)
    return _assign_page(request, db, auth, process)


@router.post("/assign/{plan_id}")
def assign(
    plan_id: int,
    request: Request,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """기계 (equipment_id) 또는 순서 (move=up|down)."""
    require_perm(auth, perm.EQUIPMENT_ASSIGN, perm.PLAN_EDIT)
    plan = db.get(WorkPlan, plan_id)
    if plan is None:
        raise NotFoundError("작업계획을 찾을 수 없어요.")
    code = plan.work_order.process_code
    if code not in _assignable(db, auth):
        raise ForbiddenError("담당 공정이 아니에요.")
    sp = db.begin_nested()
    try:
        move = data.get("move")
        if move in ("up", "down"):
            planning.move_plan(db, plan, -1 if move == "up" else 1)
        else:
            eq = str(data.get("equipment_id") or "")
            planning.assign_equipment(db, plan, int(eq) if eq.isdigit() else None)
        sp.commit()
    except BusinessError as e:
        sp.rollback()
        return _assign_page(request, db, auth, code, toast=e.display(), tone="error")
    return _assign_page(request, db, auth, code, toast="저장했어요")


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
        .where(planning.job_live(), WorkOrder.status != "cancelled")  # Split 뒤 공정도 (12/23)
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
                    select(WorkPlan).where(WorkPlan.work_order_id.in_([w.id for w in wos]))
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
        db.scalar(select(WorkPlan).where(WorkPlan.work_order_id == printing.id))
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
            "qr_base": str(request.base_url).rstrip("/"),  # 지금 접속한 주소 (테스트 서버면 그쪽)
        },
    )
