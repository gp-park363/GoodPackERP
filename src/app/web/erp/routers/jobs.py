"""Job 화면 (설계서 7.4·10.1·14.4).

Job은 고객 발주 확정 시 생긴다. 여기서는 준비 작업(목형·판 제작)을 처리하고,
판배열은 목형실이 확정한 판 구성과 그 판배열 파일을 받아 쓴다 (12/17).
자재 확약으로 계산된 편성 가능일·예상 완료일과 납기 위험을 본다.
"""

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core import clock, files
from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata.models import Customer, Item, Partner
from app.domain.material import rules as mat_rules
from app.domain.material import service as mat
from app.domain.material.models import PurchaseOrderLine
from app.domain.mes import permissions as mes_perm
from app.domain.mes import service as mes_svc
from app.domain.production import changes, lots, planning, rules, supplement, tooling
from app.domain.production import permissions as perm
from app.domain.production import service as prod
from app.domain.production.models import JOB_ENDED, Job, JobItem, PrepTask, WorkOrder, WorkPlan
from app.domain.sales import rules as sales_rules
from app.domain.sales.models import DeliveryCall, SalesOrder, SalesOrderLine
from app.web.erp.routers.masters import flash_redirect, form_dict, require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/production/jobs")

VIEWS = {"open": "진행 중", "risk": "납기 위험", "waiting": "자재 확약 대기", "all": "전체"}


def _job(db: Session, job_id: int) -> Job:
    job = db.get(Job, job_id)
    if job is None:
        raise NotFoundError("Job을 찾을 수 없어요.")
    return job


def job_risk(job: Job) -> str | None:
    """'late' 예상 완료 > 납기, 'waiting' 자재 확약 대기(편성 가능일 계산 불가)."""
    if job.status in ("split", "closed"):
        return None
    if job.ready_date is None:
        return "waiting"
    if job.expected_done and job.due_date and job.expected_done > job.due_date:
        return "late"
    return None


RISK = {"late": ("납기 위험", "red"), "waiting": ("자재 확약 대기", "yellow")}


@router.get("")
def list_jobs(
    request: Request,
    db: DB,
    q: str | None = None,
    view: str = "open",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.JOB_VIEW)
    view = view if view in VIEWS else "open"
    stmt = select(Job).join(SalesOrder)
    if q:
        like = f"%{q.strip()}%"
        # 고객·제품으로도 찾는다 (12/22)
        by_item = (
            select(JobItem.job_id)
            .join(Item, Item.id == JobItem.item_id)
            .where(or_(Item.name.ilike(like), Item.code.ilike(like)))
        )
        by_customer = select(Customer.id).where(Customer.name.ilike(like))
        stmt = stmt.where(
            or_(
                Job.code.ilike(like),
                SalesOrder.customer_po.ilike(like),
                SalesOrder.customer_id.in_(by_customer),
                Job.id.in_(by_item),
            )
        )
    if view != "all":
        stmt = stmt.where(planning.job_live())  # Split 뒤 품목별 공정이 남은 Job도 (12/23)
    jobs = list(db.scalars(stmt.order_by(Job.due_date.nulls_last(), Job.code).limit(300)).unique())
    risks = {j.id: job_risk(j) for j in jobs}
    if view == "risk":
        jobs = [j for j in jobs if risks[j.id] == "late"]
    elif view == "waiting":
        jobs = [j for j in jobs if risks[j.id] == "waiting"]
    return render(
        templates,
        request,
        "production/list.html",
        {
            "page_title": "Job",
            "jobs": jobs,
            "risks": risks,
            "risk_labels": RISK,
            "q": q or "",
            "view": view,
            "views": VIEWS,
            "rules": rules,
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


@router.get("/{job_id}")
def job_detail(
    request: Request, job_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.JOB_VIEW, perm.PLATE_EDIT)  # 소부 작업 목록에서 연다 (출력실)
    job = _job(db, job_id)
    reqs = mat.requirements(db, job_id=job.id)
    po_lines = {r.id: db.get(PurchaseOrderLine, r.po_line_id) for r in reqs if r.po_line_id}
    return render(
        templates,
        request,
        "production/detail.html",
        {
            "page_title": job.code,
            "job": job,
            "rules": rules,
            "mat_rules": mat_rules,
            "sales_rules": sales_rules,
            "risk": job_risk(job),
            "risk_labels": RISK,
            "reqs": reqs,
            "po_lines": po_lines,
            "today": clock.today(),
            "can_prep": auth.can(perm.PREP_EDIT),
            # 목형 = 목형실, 박·형압판·수지판 = 영업이 발주·입고 (12/17): 그 화면으로 보낸다
            "prep_screens": {
                "PP03": "/design/dies",
                "PP04": "/sales/tooling",
                "PP05": "/sales/tooling",
            },
            "can_purchase": auth.can("purchase.view"),
            "can_remake": auth.can_any(perm.PLATE_REMAKE, perm.PLATE_EDIT),
            # 외주 변경 (12/18): 외주 → 자체 / 업체 변경, 영업(고객 발주 담당) 승인 뒤 반영
            "can_os_change": auth.can(mes_perm.OS_EDIT)
            and job.status not in ("closed", "cancelled"),
            "os_pending": changes.pending_wo(db, job),
            "os_partners": _os_partners(db),
            "is_split": mes_svc.is_split,
            # 분할 납품 (12/18)
            **_split_ctx(db, job, auth),
            **_supplement_ctx(db, job, auth),
            "can_die": auth.can(perm.DIE_ORDER),
            "die_info": tooling.die_info(db, job),
            "unmet": {w.id: planning.start_conditions(db, w) for w in job.work_orders},
            "plans": {
                p.work_order_id: p
                for p in db.scalars(
                    select(WorkPlan).where(
                        WorkPlan.work_order_id.in_([w.id for w in job.work_orders])
                    )
                ).unique()
            },
        },
    )


@router.post("/{job_id}/prep/{task_id}")
def prep_status(
    job_id: int,
    task_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    task = db.get(PrepTask, task_id)
    if task is None or task.job_id != job_id:
        raise NotFoundError("준비 작업을 찾을 수 없어요.")
    require_perm(auth, perm.PREP_PERMS.get(task.task_code, perm.PREP_EDIT))
    if task.task_code == "PP03":  # 목형은 목형실이 관리한다 (12/18)
        raise BusinessError("목형은 목형실이 목형 발주 화면에서 관리해요.", "/design/dies")
    prod.set_prep_status(
        db, task, str(data.get("status") or ""), (data.get("note") or "").strip() or None
    )
    return flash_redirect(f"/production/jobs/{job_id}", "saved")


def _split_ctx(db: Session, job: Job, auth: AuthInfo) -> dict[str, Any]:
    split = job.parent_job_id is None and lots.is_split_delivery(job)
    calls = lots.open_calls(db, job) if split else []
    return {
        "split": split,
        "parent": lots.parent_of(db, job),
        "lots": lots.lots_of(db, job) if split else [],
        "assigned": lots.assigned_sheets(db, job) if split else 0,
        "sheets": lots.sheet_status(db, job) if split else None,
        "lot_sheets": {
            lot.id: (lots.lot_sheets(db, lot), lots.lot_input(db, lot) is not None)
            for lot in lots.lots_of(db, job)
        }
        if split
        else {},
        "calls": calls,
        "suggest": {c.id: lots.sheets_for(job, c.order_line_id, c.qty) for c in calls},
        "can_split": auth.can(perm.PLAN_EDIT) and job.status not in (*JOB_ENDED, "hold"),
    }


def _supplement_ctx(db: Session, job: Job, auth: AuthInfo) -> dict[str, Any]:
    """부족분 추가 생산 (12/18): 원 Job에서 라인별 부족 수량·보충 Job."""
    src = supplement.root_of(db, job)
    root = src.id == job.id
    lines = [
        supplement.line_supply(db, ji.order_line)
        for ji in job.items
        if ji.demand_kind == "order" and ji.order_line.status not in ("shipped", "cancelled")
    ] if root else []  # fmt: skip
    return {
        "sup_src": db.get(Job, job.supplement_of_id) if job.supplement_of_id else None,
        "sup_jobs": supplement.supplements_of(db, job) if root else [],
        "sup_pending": changes.pending_supplements(db, job) if root else [],
        "sup_lines": lines,
        "can_supplement": root
        and auth.can(perm.PLAN_EDIT)
        and job.status not in ("review", "cancelled")
        and job.order.status == "confirmed"
        and bool(lines),
    }


@router.post("/{job_id}/supplement")
def add_supplement(
    job_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """부족분 추가 생산 (12/18): 생산관리 요청 → 생산리더 승인 때 보충 Job (영업 알림)."""
    require_perm(auth, perm.PLAN_EDIT)
    job = _job(db, job_id)
    line = db.get(SalesOrderLine, int(data.get("line_id") or 0))
    if line is None:
        raise BusinessError("고객 발주 라인을 골라 주세요.")
    try:
        qty = Decimal(str(data.get("qty") or "").replace(",", ""))
    except InvalidOperation:
        raise BusinessError("수량을 숫자로 넣어 주세요.") from None
    due = date.fromisoformat(str(data["due_date"])) if data.get("due_date") else None
    changes.request_supplement(db, job, line, qty, str(data.get("reason") or ""), due)
    return flash_redirect(f"/production/jobs/{job.id}", "supplement_requested")


@router.post("/{job_id}/split/start")
def split_start(job_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    """분할 납품: 소부·인쇄 작업지시를 전체 수량으로 (12/18)."""
    require_perm(auth, perm.PLAN_EDIT)
    lots.start_print(db, _job(db, job_id))
    return flash_redirect(f"/production/jobs/{job_id}", "split_started")


@router.post("/{job_id}/split/close")
def split_close(job_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    """분할 납품: 인쇄 양품이 남아도 모 Job 종료 (남은 시트 = 손실, 12/18)."""
    require_perm(auth, perm.PLAN_EDIT)
    lots.close_parent(db, _job(db, job_id))
    return flash_redirect(f"/production/jobs/{job_id}", "split_closed")


@router.post("/{job_id}/split/lots")
def split_lot(
    job_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """분할 납품: 인쇄 뒤 공정을 하위 Job(Lot)으로 (12/18)."""
    require_perm(auth, perm.PLAN_EDIT)
    job = _job(db, job_id)
    try:
        sheets = int(str(data.get("sheets") or "").replace(",", ""))
    except ValueError:
        raise BusinessError("시트 수를 숫자로 넣어 주세요.") from None
    call = db.get(DeliveryCall, int(data["call_id"])) if data.get("call_id") else None
    due = date.fromisoformat(str(data["due_date"])) if data.get("due_date") else None
    lot = lots.create_lot(db, job, sheets, due, call, data.get("note"))
    return flash_redirect(f"/production/jobs/{lot.id}", "lot_created")


def _os_partners(db: Session) -> list[Partner]:
    return list(
        db.scalars(
            select(Partner)
            .where(Partner.kind.in_(("outsource", "both")), Partner.is_active.is_(True))
            .order_by(Partner.name)
        )
    )


@router.post("/{job_id}/wo/{wo_id}/outsource")
def request_os_change(
    job_id: int,
    wo_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """생산관리: 외주로 나간 공정을 자체 생산으로 돌리거나 업체를 바꾸고, 자체 생산을 외주로
    돌린다 → 영업 승인 (12/18, 12/23). back = 외주 발주 화면에서 요청했으면 그 화면으로."""
    require_perm(auth, mes_perm.OS_EDIT)
    wo = db.get(WorkOrder, wo_id)
    if wo is None or wo.job_id != job_id:
        raise NotFoundError("작업지시를 찾을 수 없어요.")
    target = str(data.get("target") or "")
    if target == "inhouse":
        cr = changes.request_wo_outsource(
            db, wo, is_outsourced=False, partner_id=None, reason=data.get("reason")
        )
    else:
        partner = db.scalar(select(Partner).where(Partner.code == target)) if target else None
        cr = changes.request_wo_outsource(
            db,
            wo,
            is_outsourced=True,
            partner_id=partner.id if partner else None,
            reason=data.get("reason"),
        )
    back = str(data.get("back") or "")
    to = back if back.startswith("/outsource/orders/") else f"/production/jobs/{job_id}"
    return flash_redirect(to, "os_change_requested" if cr.status == "pending" else "os_changed")


def _task(db: DB, job_id: int, task_id: int) -> PrepTask:
    task = db.get(PrepTask, task_id)
    if task is None or task.job_id != job_id:
        raise NotFoundError("준비 작업을 찾을 수 없어요.")
    return task


def _download(file_id: int, db: DB, purpose: str) -> Response:
    obj, fh = files.open_for_download(db, file_id, purpose=purpose)
    return StreamingResponse(
        fh,
        media_type=obj.content_type or "application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(obj.original_name)}"},
    )


@router.get("/{job_id}/layout-file")
def layout_file_download(job_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    """판배열 파일 (목형실이 판 구성에 올린 것, 12/17). 생산은 내려받기만."""
    require_perm(auth, perm.JOB_VIEW, perm.PLATE_EDIT)
    job = _job(db, job_id)
    if job.layout.file_id is None:
        raise NotFoundError("판배열 파일이 없어요.")
    return _download(job.layout.file_id, db, f"판배열 {job.layout.code}")


@router.get("/{job_id}/prep/{task_id}/file")
def prep_file_download(
    job_id: int, task_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """예전 방식(생산 PP02)으로 올린 판배열 파일 (이력)."""
    require_perm(auth, perm.JOB_VIEW)
    task = _task(db, job_id, task_id)
    if task.file_id is None:
        raise NotFoundError("파일을 찾을 수 없어요.")
    return _download(task.file_id, db, f"판배열 {task.code}")
