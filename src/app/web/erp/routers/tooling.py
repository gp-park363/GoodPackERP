"""영업 › 박·수지판 발주 (12/17): 생산 확정 때 생긴 박·형압판(PP04)·수지판(PP05) 준비 작업을
영업이 업체·금액(금형 단가표 기본값)·입고 예정일로 발주하고 입고 처리한다.
디자인부 인원은 추가 역할(design_plate)로 같은 화면을 디자인 메뉴에서 연다.
목형은 목형실 (목형 › 목형 작업)."""

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import select

from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata.models import Partner
from app.domain.production import permissions as perm
from app.domain.production import tooling
from app.domain.production.models import Job, PrepTask
from app.domain.sales import design_files as dfiles
from app.domain.sales import rules as sales_rules
from app.domain.sales.models import DesignFile
from app.web.erp.routers.masters import flash_redirect, require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB, form_dict
from app.web.shared.templating import render

router = APIRouter(prefix="/sales/tooling")

VIEW = (perm.FOIL_ORDER, perm.RESIN_ORDER)


def partners(db: DB) -> list[Partner]:
    return list(
        db.scalars(
            select(Partner)
            .where(Partner.kind.in_(("outsource", "both")), Partner.is_active.is_(True))
            .order_by(Partner.code)
        )
    )


def money(raw: Any) -> Decimal | None:
    text = str(raw or "").replace(",", "").strip()
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation as e:
        raise BusinessError("금액은 숫자로 넣어 주세요.") from e


def partner_id(db: DB, code: Any) -> int | None:
    p = db.scalar(select(Partner).where(Partner.code == str(code or "")))
    return p.id if p else None


def _int(raw: Any) -> int | None:
    text = str(raw or "").strip()
    return int(text) if text.isdigit() else None


@router.get("")
def tooling_list(
    request: Request, db: DB, view: str = "open", auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, *VIEW)
    tasks = tooling.sales_tasks(db, show_done=view == "all")
    jobs = {t.id: db.get(Job, t.job_id) for t in tasks if t.job_id}
    ps = partners(db)
    prices = {}
    for t in tasks:
        job = jobs.get(t.id)
        if t.status == "open" and job is not None:
            kind = md_rules.TOOLING_OF_TASK[t.task_code]
            prices[t.id] = tooling.price_table(db, kind, ps, job.layout, tooling.colors_of(job))
    names = {p.id: p.name for p in db.scalars(select(Partner))}
    delivers = {t.id: tooling.default_deliver(db, t) for t in tasks if t.status == "open"}
    # 후가공 금형 파일 (12/25): 디자인부가 디자인 작업에 올린 파일을 골라 발주에 연결
    files = {
        t.id: dfiles.tooling_choices(db, tooling.job_item_ids(jobs.get(t.id)))
        for t in tasks
        if t.status == "open"
    }
    linked = {t.id: db.get(DesignFile, t.design_file_id) for t in tasks if t.design_file_id}
    return render(
        templates,
        request,
        "sales/tooling.html",
        {
            "page_title": "박·수지판 발주 현황",
            "tasks": tasks,
            "jobs": jobs,
            "partners": ps,
            "partner_names": names,
            "prices": prices,
            "delivers": delivers,
            "files": files,
            "linked": linked,
            "view": view,
            "task_names": sales_rules.PREP_TASKS,
            "can": {
                "PP04": auth.can(perm.FOIL_ORDER),
                "PP05": auth.can(perm.RESIN_ORDER),
            },
        },
    )


def _task(db: DB, task_id: int, auth: AuthInfo) -> PrepTask:
    task = db.get(PrepTask, task_id)
    if task is None or task.task_code not in tooling.SALES_TASKS:
        raise NotFoundError("금형 준비 작업을 찾을 수 없어요.")
    require_perm(auth, perm.PREP_PERMS[task.task_code])
    return task


@router.post("/{task_id}/order")
def tooling_order(
    task_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    task = _task(db, task_id, auth)
    due = str(data.get("due_date") or "").strip()
    tooling.order(
        db,
        task,
        partner_id=partner_id(db, data.get("partner_id")),
        cost=money(data.get("cost")),
        due_date=date.fromisoformat(due) if due else None,
        note=str(data.get("note") or "").strip() or None,
        deliver_partner_id=partner_id(db, data.get("deliver_partner_id")),
        design_file_id=_int(data.get("design_file_id")),
    )
    return flash_redirect("/sales/tooling", "saved")


@router.post("/{task_id}/receive")
def tooling_receive(task_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    """입고 → 박·수지판 대장에 등록, 그 화면에서 관리번호·보관 위치를 넣는다.
    외주처 납품이면 외주처 수령 대리 입력 (보통은 외주처가 포털에서)."""
    task = tooling.receive(db, _task(db, task_id, auth))
    if task.asset_id:
        return flash_redirect(f"/masterdata/plate-assets/{task.asset_id}", "plate_done")
    return flash_redirect("/sales/tooling", "saved")
