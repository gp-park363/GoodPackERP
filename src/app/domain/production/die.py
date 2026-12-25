"""목형 작업 (설계 v1.4 3.5·3.8·3.11).

- 목형(PP03)은 디자인 의뢰의 **확정된 판 구성**에서 수주 전에 발주한다.
  발주하면 판 구성이 잠긴다.
- 완료하면 목형 자산(MD)으로 등록한다. 디자인 버전이 올라가도 같은 목형 작업을 쓴다.
- 수주를 확정할 때 같은 판 구성의 목형 작업이 있으면 새로 만들지 않고 Job에 연결한다.
- 의뢰가 중지(수주 무산)되면 목형비를 옵션에 따라 처리한다:
  고객 청구 / 회사 부담 / 자산 보유 / 폐기.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit, clock, notify, numbering, setting
from app.core.auth.service import users_with_permission
from app.core.context import current_actor
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import service as md
from app.domain.masterdata import tools
from app.domain.masterdata.models import Asset, Layout, Partner
from app.domain.material import service as material
from app.domain.production import permissions as perm
from app.domain.production import rules
from app.domain.production.models import Job, PrepTask
from app.domain.sales import request as req_svc
from app.domain.sales.models import DesignRequest

DIE = "PP03"


def die_tasks(db: Session, *, request_id: int | None = None, layout_id: int | None = None):
    stmt = select(PrepTask).where(PrepTask.task_code == DIE)
    if request_id is not None:
        stmt = stmt.where(PrepTask.request_id == request_id)
    if layout_id is not None:
        stmt = stmt.where(PrepTask.layout_id == layout_id)
    return list(db.scalars(stmt.order_by(PrepTask.id)))


def active_die(db: Session, layout_id: int) -> PrepTask | None:
    """이 판 구성의 목형 작업 (생략·폐기 처리된 것 제외)."""
    return next(
        (
            t
            for t in reversed(die_tasks(db, layout_id=layout_id))
            if t.status != "skipped" and t.cost_option != "dispose"
        ),
        None,
    )


def _die_code(db: Session, lay: Layout) -> str:
    n = len(die_tasks(db, layout_id=lay.id))
    return f"{lay.code}-{DIE}" + (f"-{n + 1}" if n else "")


def die_request_for(db: Session, lay: Layout) -> DesignRequest | None:
    """목형을 발주할 수 있는 이 판의 목형 의뢰: 접수·작업·확정 중 가장 최근."""
    return next(
        (
            r
            for r in req_svc.die_requests_of_layout(db, lay.id)
            if r.status in ("accepted", "working", "confirmed")
        ),
        None,
    )


def order_die(
    db: Session,
    lay: Layout,
    *,
    partner_id: int | None,
    cost: Decimal | None = None,
    due_date: date | None = None,
    note: str | None = None,
    design_file_id: int | None = None,
) -> PrepTask:
    """목형 발주. 목형 의뢰(목형실 접수 뒤)의 확정 판만. 발주하면 판이 잠긴다 (조·배치·시트).
    design_file_id: 그 판의 칼선 도면을 발주에 연결 (선택, 12/25)."""
    req = die_request_for(db, lay)
    if req is None:
        raise BusinessError(
            "목형실이 접수한 목형 의뢰의 판에서 목형을 발주해요.",
            "판 대장에서 목형 의뢰를 만들거나, 의뢰를 먼저 접수해 주세요.",
        )
    if active_die(db, lay.id) is not None:
        raise BusinessError(f"{lay.code}에는 이미 목형 작업이 있어요.")
    if (have := tools.tool(db, lay.id, "MD")) is not None:
        raise BusinessError(f"{lay.code}에는 이미 목형이 연결돼 있어요: {have.code}")
    partner = db.get(Partner, partner_id) if partner_id else None
    if partner is None:
        raise BusinessError("목형 업체를 골라 주세요.")
    if cost is not None and cost < 0:
        raise BusinessError("목형비는 0 이상이어야 해요.")
    check_cutline(db, lay.id, design_file_id)
    md.lock_layout(db, lay, "목형 발주")  # 확정 상태 검사 포함
    task = PrepTask(
        code=_die_code(db, lay),
        task_code=DIE,
        request_id=req.id,
        layout_id=lay.id,
        reason=f"목형 의뢰 {req.code} 판 {lay.code} 기준 목형",
        status="working",
        due_date=due_date,
        partner_id=partner.id,
        cost=cost,
        ordered_at=clock.now(),
        note=note,
        design_file_id=design_file_id,
    )
    db.add(task)
    db.flush()
    audit.record(
        db,
        "order",
        "prep_task",
        task.id,
        summary=f"{task.code} {partner.name} {cost or 0:,.0f}원 (판 구성 잠금)",
    )
    return task


def check_cutline(db: Session, layout_id: int | None, design_file_id: int | None) -> None:
    """발주에 연결할 칼선 도면은 그 판의 지금 칼선 도면만."""
    from app.domain.sales import die_files

    if design_file_id is None:
        return
    if design_file_id not in {f.id for f in die_files.cutline_choices(db, layout_id)}:
        raise BusinessError("이 판의 칼선 도면만 연결할 수 있어요.")


# ================================================================ 목형 작업 확정 (12/25)
# 목형 의뢰 판: 판 구성·칼사이즈를 넣고 [기존 목형 연결] 또는 [신규·수정 발주]를 하면
# 판 구성·칼사이즈 확정과 목형 의뢰 확정이 한 번에 된다 (따로 [확정] 버튼은 없다).


def _plate_of(req: DesignRequest, ri_layout_id: int) -> Layout:
    if req.kind != "die":
        raise BusinessError("목형 의뢰의 판이 아니에요.")
    if req.status not in ("accepted", "working", "confirmed"):
        raise BusinessError("접수한 목형 의뢰에서 확정해요.", "새 의뢰면 먼저 접수해 주세요.")
    lay = next((ri.layout for ri in req.items if ri.layout_id == ri_layout_id), None)
    if lay is None:
        raise NotFoundError("의뢰에 없는 판이에요.")
    if lay.status == "stopped":
        raise BusinessError("사용 중지된 판이에요.")
    return lay


def _confirm_plate(db: Session, lay: Layout) -> None:
    if lay.status == "draft":
        md.confirm_layout(db, lay)  # 칼사이즈 검사·코드 확정·의뢰 단계 (훅)


def confirm_by_order(
    db: Session,
    req: DesignRequest,
    layout_id: int,
    *,
    partner_id: int | None,
    cost: Decimal | None = None,
    due_date: date | None = None,
    note: str | None = None,
    design_file_id: int | None = None,
    need: str = "new",
) -> PrepTask:
    """신규·수정 목형 발주 = 판 구성·칼사이즈 확정."""
    lay = _plate_of(req, layout_id)
    if active_die(db, lay.id) is not None:
        raise BusinessError(f"{lay.code}에는 이미 목형 작업이 있어요.")
    if partner_id is None or db.get(Partner, partner_id) is None:
        raise BusinessError("목형 업체를 골라 주세요.")
    check_cutline(db, lay.id, design_file_id)
    _confirm_plate(db, lay)
    task = order_die(
        db,
        lay,
        partner_id=partner_id,
        cost=cost,
        due_date=due_date,
        note=note,
        design_file_id=design_file_id,
    )
    _set_need(req, lay.id, "modify" if need == "modify" else "new")
    req_svc.refresh(db, req)
    return task


def confirm_by_link(db: Session, req: DesignRequest, layout_id: int, asset_id: int | None) -> Asset:
    """기존 목형 연결 = 판 구성·칼사이즈 확정. 발주는 없다."""
    lay = _plate_of(req, layout_id)
    if active_die(db, lay.id) is not None:
        raise BusinessError(f"{lay.code}에는 이미 목형 작업이 있어요.")
    asset = db.get(Asset, asset_id) if asset_id else None
    if asset is None or asset.kind != "MD":
        raise BusinessError("연결할 목형을 골라 주세요.")
    _confirm_plate(db, lay)
    tools.link(db, lay, asset)
    _set_need(req, lay.id, "reuse")
    audit.record(db, "link", "layout", lay.id, summary=f"{lay.code} 기존 목형 {asset.code} 연결")
    req_svc.refresh(db, req)
    return asset


def _set_need(req: DesignRequest, layout_id: int, need: str) -> None:
    for ri in req.items:
        if ri.layout_id == layout_id:
            ri.die_need = need


def complete_die(
    db: Session, task: PrepTask, *, made_on: date | None = None, life_count: int | None = None
) -> Asset:
    """목형 입고 → 완료, 목형(MD) 등록. 관리번호·보관 위치는 목형실이 넣는다.
    연결된 Job이 있으면 착수 조건이 풀린다."""
    if task.task_code != DIE or task.layout_id is None:
        raise BusinessError("판 구성의 목형 작업이 아니에요.")
    if task.status in ("done", "skipped"):
        raise BusinessError("이미 끝난 목형 작업이에요.")
    lay = db.get(Layout, task.layout_id)
    assert lay is not None
    asset = Asset(
        code=numbering.next_number(db, "asset", kind="MD"),  # 목형 ID (변경 검토 2.8)
        kind="MD",
        name=f"{lay.name} 목형",
        customer_id=lay.customer_id,
        layout_id=lay.id,
        maker_partner_id=task.partner_id,
        made_on=made_on or clock.today(),
        cost=task.cost,
        life_count=life_count,
        status="active",
    )
    db.add(asset)
    db.flush()
    tools.link(db, lay, asset)  # 판배열 목형 칸 (12/17)
    task.asset_id = asset.id
    task.status = "done"
    task.done_at = clock.now()
    if task.job_id:
        job = db.get(Job, task.job_id)
        if job is not None:
            material.refresh_job_dates(db, job)
    audit.record(db, "done", "prep_task", task.id, summary=f"{task.code} → 자산 {asset.code}")
    return asset


def receiving(db: Session) -> list[PrepTask]:
    """입고 기다리는 목형 (생산관리, 12/24): 발주했고 아직 입고·생략 전."""
    return [
        t for t in die_tasks(db) if t.ordered_at is not None and t.status not in ("done", "skipped")
    ]


def receive_die(db: Session, task: PrepTask) -> Asset:
    """목형 입고 (생산관리, 12/24): 목형 대장에 등록하고 목형실에 관리번호·보관 위치를 알린다."""
    if task.ordered_at is None:
        raise BusinessError("발주하지 않은 목형이에요.", "목형실이 먼저 발주해요.")
    asset = complete_die(db, task)
    ids = users_with_permission(db, perm.DIE_ORDER, explicit=True)
    if ids:
        notify.notify(
            db,
            "die.received",
            f"목형 입고 {task.code} → {asset.code}",
            body="생산관리가 입고했어요. 목형 대장에서 관리번호·보관 위치를 넣어 주세요.",
            link=f"/masterdata/assets/{asset.id}",
            entity="asset",
            entity_id=asset.id,
            user_ids=ids,
        )
    return asset


def link_to_job(db: Session, job: Job, why: str) -> PrepTask | None:
    """수주 확정: 같은 판 구성의 목형 작업이 아직 Job에 없으면 이 Job에 연결한다."""
    task = active_die(db, job.layout_id)
    if task is None or task.job_id is not None:
        return None
    task.job_id = job.id
    task.note = "; ".join(x for x in (task.note, f"{job.code}에 연결 ({why})") if x)
    db.flush()
    db.refresh(job, ["prep_tasks"])
    audit.record(db, "link", "prep_task", task.id, summary=f"{task.code} → {job.code}")
    return task


# ================================================================ 수주 무산 → 목형비 처리 (3.11)


def needs_cost_decision(
    task: PrepTask, req: DesignRequest | None, job_cancelled: bool = False
) -> bool:
    """목형비 처리 결정 대상: 의뢰 중지(수주 전) 또는 연결된 Job이 수주 취소로 취소됨 (12/18)."""
    return (
        task.task_code == DIE
        and task.ordered_at is not None
        and task.cost_option is None
        and (job_cancelled or (task.job_id is None and req is not None and req.status == "stopped"))
    )


def job_cancelled(db: Session, task: PrepTask) -> bool:
    job = db.get(Job, task.job_id) if task.job_id else None
    return job is not None and job.status == "cancelled"


def pending_cost_decisions(db: Session) -> list[PrepTask]:
    """목형비 처리 결정 대기: 의뢰 중지, 또는 수주 취소로 Job 취소 (의뢰 없는 목형 포함, 12/23)."""
    rows = db.execute(
        select(PrepTask, DesignRequest)
        .outerjoin(DesignRequest, DesignRequest.id == PrepTask.request_id)
        .where(
            PrepTask.task_code == DIE,
            PrepTask.cost_option.is_(None),
            PrepTask.ordered_at.is_not(None),
        )
        .order_by(PrepTask.id)
    ).all()
    return [t for t, r in rows if needs_cost_decision(t, r, job_cancelled(db, t))]


def on_request_stopped(db: Session, req: DesignRequest) -> None:
    """의뢰 중지 → 발주한 목형이 있으면 처리 결정 대상. 결정 권한자에게 알린다."""
    tasks = [t for t in die_tasks(db, request_id=req.id) if needs_cost_decision(t, req)]
    if not tasks:
        return
    users = users_with_permission(db, perm.COST_DECIDE)
    default = rules.COST_OPTION[setting.get(db, setting.DIE_COST_OPTION)]
    if users:
        notify.notify(
            db,
            "die.cost",
            f"목형비 처리 결정 필요: {req.code}",
            body=", ".join(f"{t.code} {t.cost or 0:,.0f}원" for t in tasks) + f" (기본: {default})",
            link=f"/sales/requests/{req.id}",
            entity="design_request",
            entity_id=req.id,
            user_ids=users,
        )


def decide_cost(db: Session, task: PrepTask, option: str | None, note: str | None) -> None:
    """목형비 처리 결정. 비우면 설정 기본값. 폐기면 자산 폐기, 미입고면 작업 생략."""
    option = option or setting.get(db, setting.DIE_COST_OPTION)
    if option not in rules.COST_OPTION:
        raise BusinessError("처리 방법은 고객 청구·회사 부담·자산 보유·폐기 중 하나예요.")
    req = db.get(DesignRequest, task.request_id) if task.request_id else None
    if not needs_cost_decision(task, req, job_cancelled(db, task)):
        raise BusinessError("중지된 의뢰나 취소된 수주의, 처리 전 목형 작업만 결정할 수 있어요.")
    if option == "asset" and task.asset_id is None and task.status != "working":
        raise BusinessError("입고되지 않은 목형은 자산으로 보유할 수 없어요.")
    task.cost_option = option
    task.cost_decided_at = clock.now()
    task.cost_decided_by = current_actor().user_id
    task.cost_note = (note or "").strip() or None
    if option == "dispose":
        asset = db.get(Asset, task.asset_id) if task.asset_id else None
        if asset is not None:
            asset.status = "disposed"
            asset.is_active = False
        if task.status not in ("done", "skipped"):
            task.status = "skipped"
            task.done_at = clock.now()
        lay = db.get(Layout, task.layout_id) if task.layout_id else None
        if lay is not None and lay.status == "confirmed":
            md.stop_layout(db, lay)  # 목형을 버리면 그 판 구성도 쓰지 않는다
    elif option == "charge" and task.asset_id:
        asset = db.get(Asset, task.asset_id)
        if asset is not None:
            asset.owner = "customer"  # 고객이 비용을 내면 고객 소유 목형
    audit.record(
        db,
        "cost_decide",
        "prep_task",
        task.id,
        summary=f"{task.code} {rules.COST_OPTION[option]} {task.cost or 0:,.0f}원"
        + (f" — {task.cost_note}" if task.cost_note else ""),
    )


def cost_decisions(db: Session, month: str | None = None) -> list[PrepTask]:
    """결정된 목형비 처리 (월 마감·손익 참고: 회사 부담·폐기 = 손실, 고객 청구 = 별도 매출)."""
    stmt = select(PrepTask).where(PrepTask.cost_option.is_not(None))
    rows = list(db.scalars(stmt.order_by(PrepTask.cost_decided_at)))
    if month:
        rows = [
            t
            for t in rows
            if t.cost_decided_at and f"{clock.to_local(t.cost_decided_at):%Y-%m}" == month
        ]
    return rows


def summary_for_request(db: Session, req: DesignRequest) -> dict[str, Any]:
    """의뢰 화면용: 판별 목형 작업.
    목형 의뢰는 그 의뢰의 판, 디자인 의뢰는 제품이 앉은 판 (보기만)."""
    lays = req_svc.layouts_of(db, req)
    return {
        "layouts": lays,
        "dies": {lay.id: die_tasks(db, layout_id=lay.id) for lay in lays},
        "needs_decision": [
            t
            for t in die_tasks(db, request_id=req.id)
            if needs_cost_decision(t, req, job_cancelled(db, t))
        ]
        if req.kind == "die"
        else [],
    }


if on_request_stopped not in req_svc.STOP_HOOKS:
    req_svc.STOP_HOOKS.append(on_request_stopped)
