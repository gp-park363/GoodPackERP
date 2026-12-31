"""작업계획·기계 배정·출력 작업 목록·작업지시 (설계서 11장, 개발 계획 M4, 작업계획 12/16).

작업계획 (생산관리): 공정 탭 × 목록. 줄마다 근무조(오늘 야간·내일 주간)·기계(선택)를 고르면
바로 저장하고 목록을 다시 그린다. 다 정하면 [확정]으로 한 번에 확정.
기계 배정 (생산현장 공정 팀장): 확정된 계획을 근무조 × 기계로 묶어 보여 주고 기계·순서를 정한다.
"""

from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import clock
from app.core.auth.models import AppUser
from app.core.auth.service import AuthInfo, ForbiddenError
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import service as md
from app.domain.material import rules as mat_rules
from app.domain.mes import service as mes
from app.domain.mes.models import PieceLot
from app.domain.production import permissions as perm
from app.domain.production import planning, rules
from app.domain.production.models import Job, WorkOrder, WorkPlan
from app.domain.sales import permissions as sales_perm
from app.domain.sales.notes import NoteBook, piece_line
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
    msg = f"{n}건 확정했어요. 현장 기계 배정·출력 목록에 올라가요" if n else "확정할 계획이 없어요"
    if skipped:
        msg += f" (건너뜀: {'; '.join(skipped)})"
    return _plan_page(request, db, auth, data.get("process"), data.get("view"), toast=msg)


# ================================================================ 작업계획 목록·배정 현황판 (12/23)


def _day(value: str | None, default: date) -> date:
    try:
        return date.fromisoformat(value) if value else default
    except ValueError:
        return default


@router.get("/plan/list")
def plan_list_page(
    request: Request,
    db: DB,
    start: str | None = None,
    end: str | None = None,
    process: str = "",
    status: str = "",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """작업계획 목록: 기간·공정·상태로 거른 계획 (작성·확정·진행·완료)과 실적."""
    require_perm(auth, perm.JOB_VIEW, perm.FLOOR_VIEW)
    today = clock.today()
    d0 = _day(start, today - timedelta(days=1))
    d1 = _day(end, today + timedelta(days=1))
    if d1 < d0:
        d0, d1 = d1, d0
    status = status if status in rules.PLAN_STATUS else ""
    plans = planning.plan_list(db, d0, d1, process_code=process or None, status=status or None)
    return render(
        templates,
        request,
        "production/plan_list.html",
        {
            "page_title": "작업계획 목록",
            "plans": plans,
            "start": d0,
            "end": d1,
            "process": process,
            "status": status,
            "procs": planning.plan_processes(db),
            "jobs": {p.work_order.job_id: db.get(Job, p.work_order.job_id) for p in plans},
            "done": {p.work_order_id: mes.totals(db, p.work_order) for p in plans},
            "label": lambda p: planning.slot_label(p.plan_date, p.shift, today),
            "rules": rules,
        },
    )


@router.get("/board")
def board(
    request: Request,
    db: DB,
    process: str | None = None,
    day: str | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """기계별 배정 현황판 (12/23): 공정과 날짜를 고르면 그 날짜 기준 어제 야간 · 오늘 주간 ·
    오늘 야간 · 내일 주간 4칸 × 기계별 작업·부하 (작성 중 계획 포함).
    기계·순서는 기계 배정, 근무조는 작업계획에서."""
    require_perm(auth, perm.JOB_VIEW, perm.FLOOR_VIEW, perm.EQUIPMENT_ASSIGN)
    today = clock.today()
    first = _day(day, today)
    procs = planning.plan_processes(db)
    code = _proc(db, process, [p.code for p in procs])
    at = [
        (first - timedelta(days=1), planning.NIGHT),
        (first, planning.DAY),
        (first, planning.NIGHT),
        (first + timedelta(days=1), planning.DAY),
    ]
    views = (
        planning.assign_view(
            db, [code], today, at=at, statuses=("planned", "confirmed", "running", "done")
        )
        if code
        else []
    )
    machines = planning.equipments(db, code) if code else []
    # 표: 줄 = 기계 (미정은 작업이 있을 때만), 칸 = 근무조
    cells = {
        (v.d, v.shift, g.equipment.id if g.equipment else None): g for v in views for g in v.groups
    }
    unassigned = any(g.equipment is None and g.rows for v in views for g in v.groups)
    plans = [p for v in views for g in v.groups for p, _, _ in g.rows]
    return render(
        templates,
        request,
        "production/board.html",
        {
            "page_title": "기계별 배정 현황판",
            "procs": procs,
            "process": code,
            "day": first,
            "prev_day": first - timedelta(days=1),
            "next_day": first + timedelta(days=1),
            "today": today,
            "views": views,
            "rows": [*machines, *([None] if unassigned else [])],
            "cells": cells,
            "counts": {
                p.code: n
                for p in procs
                if (
                    n := len(
                        planning.plan_list(
                            db,
                            first - timedelta(days=1),
                            first + timedelta(days=1),
                            process_code=p.code,
                        )
                    )
                )
            },
            "jobs": {p.work_order.job_id: db.get(Job, p.work_order.job_id) for p in plans},
            "done": {p.work_order_id: mes.totals(db, p.work_order) for p in plans},
            "rules": rules,
        },
    )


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
            "waits": lambda w: planning.waits(db, w),
            "plate_started": planning.plate_started,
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
    notes: list[str] = []
    try:
        move = data.get("move")
        if move in ("up", "down"):
            planning.move_plan(db, plan, -1 if move == "up" else 1)
        else:
            eq = str(data.get("equipment_id") or "")
            notes = planning.assign_equipment(db, plan, int(eq) if eq.isdigit() else None)
        sp.commit()
    except BusinessError as e:
        sp.rollback()
        return _assign_page(request, db, auth, code, toast=e.display(), tone="error")
    return _assign_page(request, db, auth, code, toast=" ".join(notes) or "저장했어요")


# ================================================================ 출력 작업 목록 (태블릿)


@router.get("/plates")
def plates(
    request: Request, db: DB, preview: bool = False, auth: AuthInfo = Depends(current_auth)
) -> Response:
    # 출력 작업 = 출력 › 출력 작업 (12/16, 출력실). 출력 처리 권한으로도 연다
    require_perm(auth, sales_perm.DESIGN_VIEW, perm.PLATE_EDIT)
    return render(
        templates,
        request,
        "production/plates.html",
        {
            "page_title": "출력 작업",
            "rows": planning.plate_list(db, preview=preview),
            "preview": preview,
            "rules": rules,
            "now": clock.now(),
            "can_edit": auth.can(perm.PLATE_EDIT),
        },
    )


@router.get("/plates/usage")
def plate_usage(
    request: Request,
    db: DB,
    start: str | None = None,
    end: str | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """판 사용 개수 (12/31): 기간 안에 사내에서 출력한 판을 판형별로."""
    require_perm(auth, sales_perm.DESIGN_VIEW, perm.PLATE_EDIT)
    today = clock.today()
    try:
        lo = date.fromisoformat(start) if start else today.replace(day=1)
        hi = date.fromisoformat(end) if end else today
    except ValueError:
        raise BusinessError("날짜를 확인해 주세요.") from None
    if lo > hi:
        raise BusinessError("기간의 시작이 끝보다 늦어요.")
    rows = planning.plate_usage(db, lo, hi)
    counts = {
        name: (
            sum(int(r.res.input_qty) for r in rows if r.press == key),
            sum(int(r.res.input_qty) for r in rows if r.press == key and r.again),
        )
        for key, name in md_rules.PRESS.items()
    }
    if unknown := sum(int(r.res.input_qty) for r in rows if r.press is None):
        counts["판형 모름"] = (unknown, 0)
    return render(
        templates,
        request,
        "production/plate_usage.html",
        {
            "page_title": "판 사용 개수",
            "rows": rows,
            "counts": counts,
            "press_names": md_rules.PRESS,
            "start": lo,
            "end": hi,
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
    if status == "remake":  # 다시 출력 요청: 현장도 (Job 화면에서) → Job 화면으로 돌아간다
        require_perm(auth, perm.PLATE_REMAKE, perm.PLATE_EDIT)
    else:
        require_perm(auth, perm.PLATE_EDIT)
    wo = _wo(db, wo_id)
    warnings = planning.set_plate_status(
        db,
        wo,
        status,
        (data.get("note") or "").strip() or None,
        int(data["plates"]) if str(data.get("plates") or "").isdigit() else None,
    )
    if status == "remake":
        return flash_redirect(f"/production/jobs/{wo.job_id}", "saved")
    return flash_redirect("/production/plates", "result_warn" if warnings else "saved")


# ================================================================ 작업지시


# 작업지시 상태 보기 (12/23): 진행 중 = 대기 + 작업 중
WO_VIEWS = {
    "": "진행 중",
    "waiting": "대기",
    "blocked": "착수 조건 미충족",
    "working": "작업 중",
    "done": "완료",
    "all": "전체",
}


def _wo_view(w: WorkOrder, view: str, unmet: list[str]) -> bool:
    match view:
        case "":
            return w.status in ("waiting", "working", "remake")
        case "waiting":
            return w.status in ("waiting", "remake")
        case "blocked":
            return w.status in ("waiting", "remake") and bool(unmet)
        case "all":
            return True
        case _:
            return w.status == view


@router.get("/work-orders")
def work_orders(
    request: Request,
    db: DB,
    process: str | None = None,
    view: str = "",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """작업지시: 상태 보기(진행 중·대기·착수 미충족·작업 중·완료·전체)와 공정별 건수 (12/23)."""
    require_perm(auth, perm.JOB_VIEW)
    view = view if view in WO_VIEWS else ""
    stmt = (
        select(WorkOrder)
        .join(Job)
        .where(planning.job_live(), WorkOrder.status != "cancelled")  # Split 뒤 공정도 (12/23)
    )
    every = list(db.scalars(stmt.order_by(Job.due_date.nulls_last(), WorkOrder.code)).unique())
    unmet = {
        w.id: planning.start_conditions(db, w) if w.status in ("waiting", "remake") else []
        for w in every
    }
    in_view = [w for w in every if _wo_view(w, view, unmet[w.id])]
    view_counts = {
        v: sum(
            1
            for w in every
            if (not process or w.process_code == process) and _wo_view(w, v, unmet[w.id])
        )
        for v in WO_VIEWS
    }
    by_process: dict[tuple[str, str], int] = {}
    for w in in_view:
        key = (w.process_code, w.process.name)
        by_process[key] = by_process.get(key, 0) + 1
    wos = [w for w in in_view if not process or w.process_code == process]
    jobs = {w.job_id: db.get(Job, w.job_id) for w in wos}
    book = NoteBook(db, [j for j in jobs.values() if j is not None])
    wo_notes = {
        w.id: book.for_wo(
            jobs[w.job_id],
            w.process_code,
            piece_line(jobs[w.job_id], db.get(PieceLot, w.piece_lot_id))
            if w.piece_lot_id
            else None,
        )
        for w in wos
    }
    return render(
        templates,
        request,
        "production/work_orders.html",
        {
            "page_title": "작업지시",
            "wos": wos,
            "jobs": jobs,
            "wo_notes": wo_notes,  # 공정 비고 (12/26)
            "unmet": unmet,
            "view": view,
            "views": WO_VIEWS,
            "view_counts": view_counts,
            "by_process": sorted(by_process.items()),
            "plans": {
                p.work_order_id: p
                for p in db.scalars(
                    select(WorkPlan).where(WorkPlan.work_order_id.in_([w.id for w in wos]))
                ).unique()
            },
            "process": process or "",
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
            # 별도 포장 구성품·부속품: 공정에 넣지 않고 따로 포장해 출하 때 같이
            "separate": [
                (ji, c) for ji in job.items for c in md.separate_components(db, ji.item_id)
            ],
            "rules": rules,
            "mat_rules": mat_rules,
            "printed_at": clock.now(),
            "qr_base": str(request.base_url).rstrip("/"),  # 지금 접속한 주소 (테스트 서버면 그쪽)
        },
    )


# ================================================================ 목형 입고 (12/24, 생산관리)


@router.get("/dies")
def die_receiving(request: Request, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    """목형 입고: 목형실이 발주한 목형이 들어오면 생산관리가 입고한다 (목형 대장 등록)."""
    from app.domain.masterdata.models import Layout, Partner
    from app.domain.production import die

    require_perm(auth, perm.DIE_RECEIVE)
    tasks = die.receiving(db)
    return render(
        templates,
        request,
        "production/dies.html",
        {
            "page_title": "목형 입고",
            "tasks": tasks,
            "layouts": {t.id: db.get(Layout, t.layout_id) if t.layout_id else None for t in tasks},
            "partners": {
                t.id: db.get(Partner, t.partner_id) if t.partner_id else None for t in tasks
            },
            "jobs": {t.id: db.get(Job, t.job_id) if t.job_id else None for t in tasks},
            "today": clock.today(),
        },
    )


@router.post("/dies/{task_id}/receive")
def die_receive(task_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    from app.domain.production import die
    from app.domain.production.models import PrepTask

    require_perm(auth, perm.DIE_RECEIVE)
    task = db.get(PrepTask, task_id)
    if task is None or task.task_code != die.DIE:
        raise NotFoundError("목형 작업을 찾을 수 없어요.")
    die.receive_die(db, task)
    return flash_redirect("/production/dies", "die_done")
