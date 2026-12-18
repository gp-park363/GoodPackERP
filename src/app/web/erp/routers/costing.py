"""원가·정산·마감 화면 (설계서 12장·16.2, 개발 계획 M6).

Job 원가·배부 → 견적 대비 실제 → 매입·외주 정산 → 월 마감(매출 → 정산 → 실사 → 원가 → 잠금) → 손익.
"""

import re
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import select

from app.core import clock, setting
from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.domain.costing import period
from app.domain.costing import permissions as perm
from app.domain.costing import service as costing
from app.domain.costing.models import (
    CLOSE_STEPS,
    SETTLEMENT_KIND_LABEL,
    CostSnapshot,
    Settlement,
)
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import service as md
from app.domain.production import lots
from app.domain.production import rules as prod_rules
from app.domain.production.models import Job, PrepTask
from app.web.erp.routers.masters import flash_redirect, require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB, form_dict
from app.web.shared.templating import render

router = APIRouter(prefix="/costing")

MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def _month(v: str | None) -> str:
    if v and MONTH.match(v):
        return v
    return period.month_of(clock.today())


def _months(current: str) -> list[str]:
    y, m = (int(x) for x in current.split("-"))
    out = []
    for _ in range(6):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return out


# ================================================================ Job 원가


@router.get("/jobs")
def jobs(request: Request, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    require_perm(auth, perm.VIEW)
    rows = []
    for job in db.scalars(
        select(Job)
        .where(Job.status.in_(("running", "split", "closed", "cancelled")))
        .order_by(Job.id.desc())
    ).unique():
        rows.append(costing.job_cost(db, job))
    fixed = {s.job_id for s in db.scalars(select(CostSnapshot))}
    return render(
        templates,
        request,
        "costing/jobs.html",
        {"page_title": "Job 원가", "rows": rows, "fixed": fixed, "prod_rules": prod_rules},
    )


@router.get("/jobs/{job_id}")
def job_detail(
    request: Request, job_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.VIEW)
    job = db.get(Job, job_id)
    if job is None:
        raise NotFoundError("Job을 찾을 수 없어요.")
    cost = costing.job_cost(db, job)
    lines = [ln for ln in job.order.lines if ln.demand_kind == "order"]
    return render(
        templates,
        request,
        "costing/job.html",
        {
            "page_title": f"원가 {job.code}",
            "job": job,
            "cost": cost,
            "compares": [costing.compare_line(db, ln, cost) for ln in lines],
            "ELEMENTS": costing.ELEMENTS,
            "COMPARE_KEYS": costing.COMPARE_KEYS,
            "BASIS": {"area": "단 면적 × 조", "sheet": "조 수", "quantity": "개체 수"},
            "snaps": list(db.scalars(select(CostSnapshot).where(CostSnapshot.job_id == job.id))),
            "prod_rules": prod_rules,
            "printed": lots.printed_sheets(db, job) if cost.lots else None,
        },
    )


# ================================================================ 정산


def _settle_kinds(auth: AuthInfo) -> tuple[str, ...]:
    """정산서를 만들고 확정할 수 있는 종류 (12/18: 발주 권한에 맞게)."""
    if auth.can(perm.SETTLE):
        return tuple(perm.SETTLE_KIND)
    return tuple(k for k, p in perm.SETTLE_KIND.items() if auth.can(p))


@router.get("/settlements")
def settlements(
    request: Request, db: DB, month: str | None = None, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.SETTLE_VIEW, perm.SETTLE, *perm.SETTLE_KIND.values())
    m = _month(month)
    rows = costing.settlements(db, m)
    return render(
        templates,
        request,
        "costing/settlements.html",
        {
            "page_title": "매입·외주 정산",
            "month": m,
            "months": _months(period.month_of(clock.today())),
            "rows": rows,
            "locked": costing.month_close(db, m).lock_at is not None,
            "can_edit": bool(_settle_kinds(auth)),
            "can_kind": {k: k in _settle_kinds(auth) for k in perm.SETTLE_KIND},
            "kind_label": SETTLEMENT_KIND_LABEL,
        },
    )


@router.post("/settlements/build")
def build(
    db: DB, data: dict[str, Any] = Depends(form_dict), auth: AuthInfo = Depends(current_auth)
) -> Response:
    kinds = _settle_kinds(auth)
    if not kinds:
        require_perm(auth, perm.SETTLE)  # 권한 없음 응답
    m = _month(str(data.get("month") or ""))
    if costing.month_close(db, m).lock_at is not None:
        raise BusinessError(f"{m}은(는) 마감 잠금된 달이에요.")
    costing.build_settlements(db, m, kinds)
    return flash_redirect(f"/costing/settlements?month={m}", "settle_built")


@router.post("/settlements/{settlement_id}/confirm")
def confirm_settlement(
    settlement_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    s = db.get(Settlement, settlement_id)
    if s is None:
        raise NotFoundError("정산서를 찾을 수 없어요.")
    require_perm(auth, perm.SETTLE, perm.SETTLE_KIND[s.kind])  # 발주한 쪽이 확정 (12/18)
    costing.confirm_settlement(db, s)
    return flash_redirect(f"/costing/settlements?month={s.month}", "confirm")


# ================================================================ 월 마감


@router.get("/close")
def close(
    request: Request, db: DB, month: str | None = None, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.CLOSE_VIEW, perm.CLOSE)
    m = _month(month)
    mc = costing.month_close(db, m)
    return render(
        templates,
        request,
        "costing/close.html",
        {
            "page_title": "월 마감",
            "month": m,
            "months": _months(period.month_of(clock.today())),
            "mc": mc,
            "steps": [
                (
                    s,
                    costing.STEP_LABEL[s],
                    getattr(mc, f"{s}_at"),
                    costing.close_blockers(db, mc, s),
                )
                for s in CLOSE_STEPS
            ],
            "revenue": costing.revenue(db, m),
            "settle_total": sum((s.amount for s in costing.settlements(db, m)), 0),
            "losses": costing.losses(db, m),
            "unbilled": costing.unbilled_charges(db),
            "billed": costing.billed_charges(db, m),
            "today": clock.today(),
            "LOSS_KIND": costing.LOSS_KIND,
            "can_close": auth.can(perm.CLOSE),
        },
    )


@router.post("/charges/{task_id}/bill")
def bill_charge(
    task_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """고객 청구로 정한 목형비 청구 → 청구일 매출 (12.4)."""
    require_perm(auth, perm.CLOSE)
    task = db.get(PrepTask, task_id)
    if task is None:
        raise NotFoundError("목형 작업을 찾을 수 없어요.")
    raw = str(data.get("amount") or "").replace(",", "").strip()
    try:
        amount = Decimal(raw) if raw else None
        on = date.fromisoformat(str(data.get("billed_on"))) if data.get("billed_on") else None
    except InvalidOperation, ValueError:
        raise BusinessError("청구 금액·날짜를 확인해 주세요.") from None
    costing.bill_charge(db, task, auth.user_id, amount=amount, on=on)
    m = period.month_of(task.billed_on or clock.today())
    return flash_redirect(f"/costing/close?month={m}", "charge_billed")


@router.get("/charges/{task_id}/invoice")
def charge_invoice(
    request: Request, task_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """준비 비용(목형비) 청구서: 거래명세서 형식, 브라우저 인쇄."""
    require_perm(auth, perm.CLOSE_VIEW, perm.CLOSE)  # 월 마감 화면에서 연다
    task = db.get(PrepTask, task_id)
    if task is None or task.billed_on is None:
        raise NotFoundError("청구한 목형비가 아니에요.")
    row = next(r for r in costing.billed_charges(db, None) if r.task.id == task.id)
    supply = row.amount
    cust = row.request.customer if row.request else None
    rate, vat = md.vat_of(cust, supply)  # 고객 세금형태 (12/14)
    return templates.TemplateResponse(
        request,
        "costing/charge_invoice.html",
        {
            "c": row,
            "supply": supply,
            "vat": vat,
            "vat_rate": rate,
            "tax_label": md_rules.TAX_TYPE[cust.tax_type] if cust else "과세",
            "total": supply + vat,
            "company": setting.company(db),
        },
    )


@router.post("/close/{month}/unlock")
def unlock(
    month: str,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.CLOSE)
    m = _month(month)
    costing.unlock(db, costing.month_close(db, m), (data.get("reason") or "").strip())
    return flash_redirect(f"/costing/close?month={m}", "unlocked")


@router.post("/close/{month}/{step}")
def close_step(
    month: str,
    step: str,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.CLOSE)
    if step not in CLOSE_STEPS:
        raise NotFoundError("마감 단계를 찾을 수 없어요.")
    m = _month(month)
    costing.finish_step(
        db, costing.month_close(db, m), step, auth.user_id, (data.get("note") or "").strip() or None
    )
    return flash_redirect(f"/costing/close?month={m}", "close_step")


# ================================================================ 손익


@router.get("/pnl")
def pnl(
    request: Request,
    db: DB,
    month: str | None = None,
    by: str = "order",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.VIEW)
    m = None if month == "all" else _month(month)
    by = by if by in costing.GROUPS else "order"
    rows = costing.pnl(db, m, by)
    total = costing.PnlRow("total", "합계")
    for r in rows:
        total.revenue += r.revenue
        total.cost += r.cost
        total.qty += r.qty
        total.compare_cost += r.compare_cost
    losses = costing.losses(db, m)
    loss = sum((r.amount for r in losses), costing.ZERO)
    return render(
        templates,
        request,
        "costing/pnl.html",
        {
            "page_title": "손익 리포트",
            "month": m or "all",
            "months": _months(period.month_of(clock.today())),
            "by": by,
            "GROUPS": costing.GROUPS,
            "rows": rows,
            "total": total,
            "losses": losses,
            "loss": loss,
            "net": total.profit - loss,
            "LOSS_KIND": costing.LOSS_KIND,
        },
    )
