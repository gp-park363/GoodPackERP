"""M5 데모 데이터: 기존 Job의 외주 발주 초안을 맞추고, 첫 외주(코팅)는 발주까지 해 둔다.

M4 데모 다음에 넣는다. 데모 고객 발주 Job의 외주 발주를 보냈으면 초안만 맞추고 끝낸다.
직접 넣은 Job의 외주 발주는 보내지 않는다 (12/16).
"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.mes import service as mes
from app.domain.mes.models import OutsourceOrder
from app.domain.production.models import Job, WorkOrder
from app.domain.sales.demo import DEMO_PO
from app.domain.sales.models import SalesOrder


def seed_mes_demo(db: Session) -> list[str]:
    log: list[str] = []
    n = mes.ensure_outsource_orders(db)
    if n:
        log.append(f"외주 발주 초안: {n}건 (M5 이전 Job)")
    demo = (
        select(OutsourceOrder)
        .join(WorkOrder, WorkOrder.id == OutsourceOrder.work_order_id)
        .join(Job, Job.id == WorkOrder.job_id)
        .join(SalesOrder, SalesOrder.id == Job.order_id)
        .where(SalesOrder.customer_po == DEMO_PO)
    )
    sent = db.scalars(demo.where(OutsourceOrder.status != "draft")).all()
    if sent:  # 외주처 단가가 있으면 생산 확정 때 이미 보냈다 (12/17)
        log.append(f"외주 발주 {len(sent)}건 발송됨 (생산 확정 때 자동)")
        return log
    first = db.scalar(demo.where(OutsourceOrder.status == "draft").order_by(OutsourceOrder.id))
    if first is not None:
        mes.send_os(db, first)
        log.append(f"외주 발주 {first.code} → {first.partner.name}")
    return log
