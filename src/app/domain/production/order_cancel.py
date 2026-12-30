"""고객 발주 전체 취소 (12/18): 영향 미리 보기와 취소 뒤 정리.

- 영향(cancel_impact): 영업 담당이 취소 팝업에서 확인, 생산리더가 승인 화면에서, 영업리더 알림에.
- 정리: Split 전 Job은 취소(편성 해제·작업지시·판 폐기·외주 발주, production.service),
  Split 뒤 Job은 포장 전 개체 Lot 작업을 멈추고 외주 발주를 취소한다(만든 수량은 재고로).
  준비 작업은 발주 전이면 생략, 발주한 박·수지판은 담당에 확인 알림,
  목형은 다른 고객 발주에 쓸 수 있어 그대로 두고 비용 결정 알림.
  납품 요청·승인 대기 요청·확정 전 출하 지시도 함께 정리한다.
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit, clock, notify
from app.core.auth.service import users_with_permission
from app.domain.material.models import PurchaseOrder, PurchaseOrderLine
from app.domain.mes import service as mes
from app.domain.mes.models import PieceLot
from app.domain.production import die, planning
from app.domain.production import permissions as perm
from app.domain.production.models import (
    ChangeRequest,
    Job,
    JobItem,
    PrepTask,
    WorkPlan,
)
from app.domain.sales.models import DeliveryCall, SalesOrder

PREP_NAME = {"PP02": "판배열", "PP03": "목형", "PP04": "박·형압판", "PP05": "수지판"}
ZERO = Decimal(0)


def jobs_of(db: Session, o: SalesOrder) -> list[Job]:
    ids = [ln.id for ln in o.lines]
    if not ids:
        return []
    return list(
        db.scalars(
            select(Job)
            .join(JobItem, JobItem.job_id == Job.id)
            .where(JobItem.order_line_id.in_(ids), Job.status != "cancelled")
            .order_by(Job.id)
        ).unique()
    )


def _wip_pieces(db: Session, job: Job) -> list[PieceLot]:
    return list(
        db.scalars(select(PieceLot).where(PieceLot.job_id == job.id, PieceLot.status == "wip"))
    )


def _open_prep(job: Job) -> list[PrepTask]:
    return [t for t in job.prep_tasks if t.status not in ("done", "skipped")]


def impact(db: Session, o: SalesOrder) -> list[str]:
    """전체 취소 영향 (한 줄씩)."""
    if o.status != "confirmed":
        return []
    out: list[str] = []
    for job in jobs_of(db, o):
        if job.status == "closed":
            continue  # 분할 납품 모 Job: 인쇄 끝, Lot에서 본다
        if job.status == "split":
            wip = _wip_pieces(db, job)
            if wip:
                qty = sum((p.qty for p in wip), ZERO)
                out.append(
                    f"{job.code}: Split 뒤 포장 전 개체 Lot {len(wip)}개({qty:,.0f}EA) 작업 중단, "
                    "만든 수량은 재고로 남아요"
                )
        else:
            left = [w for w in job.work_orders if w.status in ("waiting", "working", "remake")]
            done = [w for w in job.work_orders if w.status == "done"]
            line = f"{job.code} 취소: 작업지시 {len(left)}개 취소"
            planned = [
                w for w in left
                if (p := db.scalar(select(WorkPlan).where(WorkPlan.work_order_id == w.id)))
                and p.status in planning.ACTIVE_PLAN
            ]  # fmt: skip
            if planned:
                line += f", 작업계획 {len(planned)}건 편성 해제"
            out.append(line)
            if done:
                names = ", ".join(sorted({w.process.name for w in done}))
                out.append(f"{job.code}: 이미 실적이 있는 공정({names}) 원가는 손실 원가로 남아요")
            if any(w.process_code == planning.PLATE and w.status == "done" for w in done):
                out.append(f"{job.code}: 소부한 판 폐기 (손실 원가)")
        for wo in job.work_orders:
            os = mes.os_of(db, wo)
            if os is None or os.status in ("done", "cancelled"):
                continue
            if wo.piece_lot_id is None and job.status == "split":
                continue
            sent = os.status != "draft"
            out.append(
                f"외주 발주 {os.code} {os.partner.name} 취소"
                + (" — 이미 보내 외주처에 취소 알림이 가요" if sent else " (보내기 전)")
            )
        for po in _job_pos(db, job):
            out.append(
                f"원지·자재 발주 {po.code} {po.partner.name}: 자동 취소 안 함, "
                "구매 담당이 취소할지 재고로 받을지 정해요"
            )
        for t in _open_prep(job):
            name = PREP_NAME.get(t.task_code, t.task_code)
            if t.ordered_at is None and t.status == "open":
                out.append(f"준비 작업 {t.code} {name}: 생략")
            elif t.task_code == die.DIE:
                out.append(
                    f"목형 {t.code}: 그대로 둬요 (다른 고객 발주에 씀), 목형비 처리 결정 알림"
                )
            else:
                out.append(f"{name} {t.code}: 발주돼 담당에게 업체 취소 확인 알림")
        for t in job.prep_tasks:
            if t.task_code == die.DIE and t.status == "done" and t.cost_option is None and t.cost:
                out.append(f"목형 {t.code} 완료 ({t.cost:,.0f}원): 목형비 처리 결정 알림")
    calls = _open_calls(db, o)
    if calls:
        out.append(f"분할 납품 요청 {len(calls)}건 취소")
    crs = _pending_crs(db, o)
    if crs:
        out.append(f"승인 대기 중인 변경 요청 {len(crs)}건 철회")
    drafts = _draft_shipments(db, o)
    if drafts:
        out.append(f"확정 전 출하 지시 {', '.join(s.code for s in drafts)} 취소")
    return out


def _job_pos(db: Session, job: Job) -> list[PurchaseOrder]:
    pos: dict[int, PurchaseOrder] = {}
    for ln in db.scalars(
        select(PurchaseOrderLine).where(
            PurchaseOrderLine.job_id == job.id,
            PurchaseOrderLine.status.not_in(("done", "cancelled", "rejected")),
        )
    ):
        po = db.get(PurchaseOrder, ln.po_id)
        if po is not None:
            pos[po.id] = po
    return list(pos.values())


def _open_calls(db: Session, o: SalesOrder) -> list[DeliveryCall]:
    ids = [ln.id for ln in o.lines]
    if not ids:
        return []
    return list(
        db.scalars(
            select(DeliveryCall).where(
                DeliveryCall.order_line_id.in_(ids), DeliveryCall.status == "open"
            )
        )
    )


def _pending_crs(db: Session, o: SalesOrder) -> list[ChangeRequest]:
    return list(
        db.scalars(
            select(ChangeRequest).where(
                ChangeRequest.order_id == o.id,
                ChangeRequest.status == "pending",
                ChangeRequest.kind != "cancel_order",
            )
        )
    )


def _draft_shipments(db: Session, o: SalesOrder) -> list:
    from app.domain.shipping.models import Shipment

    return list(
        db.scalars(select(Shipment).where(Shipment.order_id == o.id, Shipment.status == "draft"))
    )


# ------------------------------------------------------------ 취소 때 정리


def stop_split_job(db: Session, job: Job, reason: str | None) -> list[str]:
    """Split 뒤 Job: 포장 전 개체 Lot 작업지시 중단·외주 발주 취소. 만든 수량은 재고로."""
    stopped = []
    for wo in job.work_orders:
        if wo.piece_lot_id is None or wo.status not in ("waiting", "working", "remake"):
            continue
        plan = db.scalar(select(WorkPlan).where(WorkPlan.work_order_id == wo.id))
        if plan is not None and plan.status in planning.ACTIVE_PLAN:
            planning.unplace(db, wo)
        wo.status = "cancelled"
        stopped.append(wo.code)
    out = mes.cancel_outsourcing(db, job)
    if stopped:
        audit.record(
            db, "stop", "job", job.id,
            summary=f"{job.code} 고객 발주 취소로 Split 뒤 작업 중단: {', '.join(stopped)}",
        )  # fmt: skip
        out.insert(0, f"{job.code} Split 뒤 작업지시 {len(stopped)}개 중단 (만든 수량은 재고)")
        planning._notify_planners(
            db, f"고객 발주 취소: {job.code} 작업 중단", reason, f"/production/jobs/{job.id}"
        )
    return out


def close_prep(db: Session, job: Job, reason: str | None) -> list[str]:
    """준비 작업: 발주 전이면 생략, 발주한 박·수지판은 담당에 알림, 목형은 그대로 + 비용 결정."""
    out = []
    for t in job.prep_tasks:
        name = PREP_NAME.get(t.task_code, t.task_code)
        if t.status in ("done", "skipped"):
            if t.task_code == die.DIE and t.status == "done" and t.cost_option is None and t.cost:
                _tell_cost(db, job, t)
                out.append(f"목형 {t.code}: 목형비 처리 결정 알림")
            continue
        if t.ordered_at is None and t.status == "open":
            t.status, t.done_at = "skipped", clock.now()
            t.note = f"고객 발주 취소로 생략: {reason or ''}".strip()
            out.append(f"준비 작업 {t.code} {name} 생략")
            continue
        if t.task_code == die.DIE:
            _tell_cost(db, job, t)
            out.append(f"목형 {t.code}: 그대로 둠, 목형비 처리 결정 알림")
            continue
        ids = users_with_permission(db, perm.PREP_PERMS.get(t.task_code, perm.PREP_EDIT))
        if ids:
            notify.notify(
                db,
                "prep.order_cancel",
                f"{name} {t.code} 확인: {job.order.code} 고객 발주 취소",
                body="발주한 판이에요. 업체에 취소할지, 받아서 보관할지 정해 주세요.",
                link=f"/production/jobs/{job.id}",
                entity="prep_task",
                entity_id=t.id,
                user_ids=ids,
            )
        out.append(f"{name} {t.code}: 담당에게 업체 확인 알림")
    return out


def _tell_cost(db: Session, job: Job, t: PrepTask) -> None:
    ids = users_with_permission(db, perm.COST_DECIDE, explicit=True)
    if not ids:
        return
    # 의뢰 없는 목형(재주문 등)은 목형 화면에서 정한다 (12/23)
    link = f"/sales/requests/{t.request_id}" if t.request_id else "/design/dies?tab=cost"
    notify.notify(
        db,
        "die.cost",
        f"목형비 처리 결정 필요: {t.code} ({job.order.code} 고객 발주 취소)",
        body=f"{t.cost or 0:,.0f}원. 고객 청구·회사 부담·자산 보유·폐기 중 정해 주세요.",
        link=link,
        entity="prep_task",
        entity_id=t.id,
        user_ids=ids,
    )


def on_order_cancelled(db: Session, o: SalesOrder, reason: str | None) -> list[str]:
    """고객 발주 단위 정리: 납품 요청 취소, 승인 대기 요청 철회, 확정 전 출하 지시 취소."""
    from app.domain.shipping import service as shipping

    out = []
    calls = _open_calls(db, o)
    for c in calls:
        c.status = "cancelled"
    if calls:
        out.append(f"분할 납품 요청 {len(calls)}건 취소")
    crs = _pending_crs(db, o)
    for cr in crs:
        cr.status, cr.decided_at = "withdrawn", clock.now()
        cr.decision_note = "고객 발주 전체 취소로 철회"
    if crs:
        out.append(f"승인 대기 요청 {len(crs)}건 철회")
    for sh in _draft_shipments(db, o):
        shipping.cancel(db, sh)
        out.append(f"출하 지시 {sh.code} 취소")
    db.flush()
    return out
