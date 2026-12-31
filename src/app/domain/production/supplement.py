"""부족분 추가 생산 (12/18): 불량으로 발주서 수량이 모자라면 생산관리가 보충 Job을 바로 만든다.

- 보충 Job = 원 Job과 같은 발주서·판 구성·공정 (번호 원 Job-R1, R2 …). 생산 확정 조건(디자인·목형
  확정)은 원 Job에서 이미 통과했으니 다시 묻지 않는다. 목형·수지판은 있는 것을 쓰고, 오프셋 판은
  인쇄 뒤 폐기가 기본이라 출력부터 다시 한다. 원지·판재는 재고 충당 → 모자라면 발주 초안.
- 분할 납품 라인이어도 보충 Job은 일반 Job으로 한 번에 끝낸다 (보통 소량).
- 원가: 보충분 재고 단가 = 원 Job 개당 원가. 보충 Job 원가 중 그것을 넘는 부분 = 불량 손실.
- 생산관리가 요청 → 생산리더 승인(변경 승인 화면) 때 만든다. 만들면 발주서 담당 영업에 알린다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.calc import job as job_calc
from app.core import audit, notify, setting
from app.core.auth.service import users_with_permission
from app.core.errors import BusinessError
from app.domain.mes.models import PieceLot
from app.domain.production import planning
from app.domain.production.models import JOB_ENDED, Job, JobItem, JobRouting
from app.domain.sales.models import SalesOrderLine

ZERO = Decimal(0)


def root_of(db: Session, job: Job) -> Job:
    """원 Job: Lot이면 모 Job, 보충 Job이면 그 원 Job."""
    while True:
        nxt = job.parent_job_id or job.supplement_of_id
        if nxt is None:
            return job
        got = db.get(Job, nxt)
        if got is None:
            return job
        job = got


def supplements_of(db: Session, job: Job) -> list[Job]:
    return list(
        db.scalars(select(Job).where(Job.supplement_of_id == job.id).order_by(Job.id)).unique()
    )


@dataclass
class LineSupply:
    line: SalesOrderLine
    made: Decimal  # 완성(재고 입고) 수량
    coming: Decimal  # 진행 중 예상 (Split 뒤 개체 Lot + Split 전 Job 예상 양품)
    shortage: Decimal  # 발주서 수량 − 완성 − 진행 중 (0 이상)


def line_supply(db: Session, line: SalesOrderLine) -> LineSupply:
    pieces = list(db.scalars(select(PieceLot).where(PieceLot.order_line_id == line.id)))
    made = sum((p.qty for p in pieces if p.status in ("stocked", "done")), ZERO)
    coming = sum((p.qty for p in pieces if p.status == "wip"), ZERO)
    split_jobs = {p.job_id for p in pieces}
    for ji in db.scalars(select(JobItem).where(JobItem.order_line_id == line.id)):
        job = db.get(Job, ji.job_id)
        if job is None or job.status in JOB_ENDED or job.id in split_jobs:
            continue
        if job.parent_job_id is None and job.supplement_of_id is None and _has_lots(db, job):
            continue  # 분할 납품 모 Job: Lot이 나눠 가진다 (Lot 쪽에서 센다)
        coming += ji.expected_qty
    return LineSupply(line, made, coming, max(line.qty - made - coming, ZERO))


def _has_lots(db: Session, job: Job) -> bool:
    return bool(db.scalar(select(func.count(Job.id)).where(Job.parent_job_id == job.id)))


def _children(job: Job, line: SalesOrderLine) -> dict[int, Decimal]:
    """같은 판 구성품(속지) 라인: 부모 1개당 수량."""
    out = {}
    for ji in job.items:
        child = ji.order_line
        if child.parent_line_id == line.id and line.qty:
            out[child.id] = child.qty / line.qty
    return out


def check(db: Session, src: Job, line: SalesOrderLine, qty: Decimal, reason: str) -> None:
    """보충 Job을 만들 수 있나 (요청 때·승인 때 모두)."""
    if not reason.strip():
        raise BusinessError("사유를 적어 주세요 (예: 인쇄 불량 300개).")
    if qty <= 0:
        raise BusinessError("수량은 0보다 커야 해요.")
    if line.demand_kind != "order" or line.id not in {ji.order_line_id for ji in src.items}:
        raise BusinessError("이 Job의 발주서 라인을 골라 주세요.")
    if line.status in ("shipped", "cancelled") or src.order.status != "confirmed":
        raise BusinessError("진행 중인 발주서 라인만 추가 생산해요.")
    if src.status in ("review", "cancelled"):
        raise BusinessError("진행 중인 Job에서만 추가 생산해요.")


def create_supplement(
    db: Session,
    job: Job,
    line: SalesOrderLine,
    qty: Decimal,
    reason: str,
    due_date: date | None = None,
) -> Job:
    """보충 Job 생성 (생산리더 승인 때): 원 Job과 같은 판 구성으로 이 라인 부족 수량만큼."""
    from app.domain.material import service as material
    from app.domain.mes import service as mes

    src = root_of(db, job)
    reason = (reason or "").strip()
    check(db, src, line, qty, reason)
    ratio = _children(src, line)
    demands = []
    for ji in src.items:
        if ji.order_line_id == line.id:
            need = int(qty)
        elif ji.order_line_id in ratio:
            need = int((qty * ratio[ji.order_line_id]).to_integral_value())
        else:
            need = 0  # 같은 판의 다른 품목: 여분으로 나온다
        demands.append(job_calc.ItemDemand(ji.item.code, need, ji.up))
    spare = int(setting.get(db, setting.DEFAULT_SPARE_SHEETS))
    plan = job_calc.plan_input(demands, src.yield_rate, spare)
    n = len(supplements_of(db, src)) + 1
    sup = Job(
        code=f"{src.code}-R{n}",
        order_id=src.order_id,
        layout_id=src.layout_id,
        status="preparing",
        input_sheets=plan.input_sheets,
        spare_sheets=spare,
        plates=src.plates,
        ctp=src.ctp,
        yield_rate=src.yield_rate,
        due_date=due_date or line.due_date or src.due_date,
        note=f"부족분 추가 생산: {reason}",
        supplement_of_id=src.id,
    )
    db.add(sup)
    db.flush()
    for ji, p in zip(src.items, plan.items, strict=True):
        sup.items.append(
            JobItem(
                order_line_id=ji.order_line_id,
                item_id=ji.item_id,
                demand_kind=ji.demand_kind,
                design_id=ji.design_id,
                up=ji.up,
                required_qty=Decimal(p.required_qty),
                expected_qty=Decimal(p.expected_qty),
                overrun_qty=Decimal(max(p.overrun_qty, 0)),
            )
        )
    for r in src.routing:
        sup.routing.append(
            JobRouting(
                seq=r.seq,
                process_code=r.process_code,
                process_detail_id=r.process_detail_id,
                is_outsourced=r.is_outsourced,
                partner_id=r.partner_id,
            )
        )
    db.flush()
    planning.create_work_orders(db, sup)
    mes.create_outsource_orders(db, sup)
    material.plan_materials(db, src.order, [sup], lines=[])  # 원지·판재·부속품 (재고 → 발주 초안)
    material.refresh_job_dates(db, sup)
    if line.status == "produced":  # 다시 생산 중
        line.status = "producing"
    audit.record(
        db, "supplement", "job", sup.id,
        summary=f"{sup.code} 부족분 {line.item.name} {qty:,.0f}개 ({reason})",
    )  # fmt: skip
    _tell(db, sup, line, qty, reason)
    return sup


def _tell(db: Session, sup: Job, line: SalesOrderLine, qty: Decimal, reason: str) -> None:
    """영업에 알림: 발주서 작성자 (영업 권한이 없으면 영업 발주서 담당 전체)."""
    sales_ids = users_with_permission(db, "sales.order.edit", explicit=True)
    owner = sup.order.created_by
    ids = [owner] if owner and owner in sales_ids else sales_ids
    if not ids:
        return
    notify.notify(
        db,
        "job.supplement",
        f"부족분 추가 생산: {sup.code} {line.item.name} {qty:,.0f}개",
        body=f"생산리더 승인으로 보충 생산해요. {reason}. 납기 {sup.due_date or '-'}",
        link=f"/sales/orders/{sup.order_id}?tab=jobs",
        entity="job",
        entity_id=sup.id,
        user_ids=sorted(set(ids)),
    )
