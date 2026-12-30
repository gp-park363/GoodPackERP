"""M6 데모 데이터: 두 번째 고객 발주를 처음부터 끝까지 돌려 출하·정산·원가를 볼 수 있게 한다.

기존 데모 Job(인쇄 계획 보드용)은 건드리지 않는다. 두 번째 데모 고객 발주(PO-DEMO-0002)가 있으면
아무것도 안 한다. 데모 고객 발주(PO-DEMO-0001)를 본떠 만든다 (직접 넣은 고객 발주는 안 쓴다, 12/16).
`finish_job`은 테스트에서도 쓴다: 자재 입고 → 소부·인쇄 → 외주 직송 → 사내 반입 → Split → 포장.
"""

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock
from app.domain.costing import period
from app.domain.costing import service as costing
from app.domain.masterdata.models import Equipment
from app.domain.material import service as mat
from app.domain.material.models import PurchaseOrder, PurchaseOrderLine
from app.domain.mes import service as mes
from app.domain.mes.models import LotMove
from app.domain.production import planning
from app.domain.production import service as prod
from app.domain.production.models import Job, WorkOrder, WorkPlan
from app.domain.sales import release
from app.domain.sales import service as sales
from app.domain.sales.demo import DEMO_PO
from app.domain.sales.models import SalesOrder
from app.domain.shipping import service as shipping

ME = mes.Actor(user_id=None)
DEMO_PO_2 = "PO-DEMO-0002"
ZERO = Decimal(0)


def _receive_materials(db: Session, job: Job) -> None:
    pos = db.scalars(
        select(PurchaseOrder)
        .join(PurchaseOrderLine, PurchaseOrderLine.po_id == PurchaseOrder.id)
        .where(PurchaseOrderLine.job_id == job.id)
    ).unique()
    for po in pos:
        if po.status == "draft":
            mat.send_po(db, po)
        for ln in po.lines:
            if ln.job_id != job.id or ln.status in ("done", "cancelled", "rejected"):
                continue
            if not ln.deliveries:
                mat.accept(db, po, ln, [(ln.qty, clock.today())], mat.Actor(user_id=None))
            # 외주처 직납이면 그 외주처가 포털에서 수령 확인 (14.5)
            who = mat.Actor(user_id=None, partner_id=po.deliver_partner_id)
            for d in ln.deliveries:
                if d.status in ("confirmed", "shipped"):
                    mat.receive(db, d, d.qty, None, actor=who if po.deliver_partner_id else None)


def _plan(db: Session, job: Job) -> None:
    for t in job.prep_tasks:
        if t.status not in ("done", "skipped"):
            prod.set_prep_status(db, t, "done", "데모")
    printing = planning.wo_of(job, planning.PRINT)
    p02 = db.scalar(select(Equipment).where(Equipment.code == "PR000002"))
    if printing is not None and p02 is not None:
        planning.set_plan(db, printing, (clock.today(), planning.NIGHT), p02.id)
        plan = db.scalar(select(WorkPlan).where(WorkPlan.work_order_id == printing.id))
        if plan is not None:  # 이 Job 계획만 확정 (다른 Job 계획은 그대로)
            plan.status, plan.confirmed_at = "confirmed", clock.now()


def _outsource_step(db: Session, wo: WorkOrder, *, first: bool) -> None:
    them = mes.Actor(user_id=None, partner_id=wo.partner_id, method="portal")
    job = mes.job_of(db, wo)
    if mes.holder(db, wo) == wo.partner_id:  # 원지·원단을 외주처로 직납받았다
        qty = mes.input_qty(db, wo)
    else:
        if first:
            mes.ship(db, wo, ME)  # 사급 출고
        mv = mes.open_move(db, job, mes.piece_of(db, wo))
        assert mv is not None
        mes.receive_move(db, mv, them, mv.qty, None)
        qty = mv.qty
    loss = Decimal(5)
    mes.record_result(
        db, wo, them, input_qty=qty, good_qty=qty - loss, defect_qty=loss,
        defect_reason="coating",
    )  # fmt: skip
    mes.ship(db, wo, them)


def finish_job(db: Session, job: Job, *, stop_before_last: bool = False) -> None:
    """데모·테스트용: Job 하나를 포장 완료까지 진행한다 (외주 발주는 모두 발주·수락).
    stop_before_last=True면 마지막 공정 실적(포장 정보와 같이 넣는다)은 넣지 않는다 (12/23)."""
    _receive_materials(db, job)
    _plan(db, job)
    for wo in job.work_orders:
        os = mes.os_of(db, wo)
        if os is not None and os.status == "draft":
            mes.send_os(db, os)
        if os is not None and os.status == "sent":
            them = mes.Actor(user_id=None, partner_id=os.partner_id)
            mes.os_reply(db, os, them, "accept", start=clock.today(), finish=clock.today())
    first_out = True
    for wo in list(job.work_orders):
        if wo.piece_lot_id is not None or wo.status == "done":
            continue
        if mes.is_split(wo):
            break
        if wo.is_outsourced:
            _outsource_step(db, wo, first=first_out)
            first_out = False
            continue
        back = db.scalar(
            select(LotMove).where(LotMove.job_id == job.id, LotMove.status == "shipped")
        )
        if back is not None and back.to_kind == "inhouse":
            mes.receive_move(db, back, ME, back.qty, None)
        qty = mes.input_qty(db, wo)
        loss = ZERO if wo.process_code == planning.PLATE else Decimal(3)
        mes.record_result(
            db, wo, ME, input_qty=qty, good_qty=qty - loss, defect_qty=loss,
            defect_reason="print" if loss else None,
        )  # fmt: skip
    swo = mes.split_wo(job)
    who = ME
    if swo is not None and swo.is_outsourced:  # 싸바리: 외주 입고 때 외주사가 Split
        who = mes.Actor(user_id=None, partner_id=swo.partner_id, method="portal")
        mv = mes.open_move(db, job, None) or mes.ship(db, swo, ME)
        mes.receive_move(db, mv, who, mv.qty, None)
    sheets = job.wip_qty or ZERO
    rows = {ji.item_id: (sheets * ji.up, ZERO) for ji in job.items}
    pieces = mes.split(db, job, who, input_sheets=sheets, done_sheets=sheets, rows=rows)
    for p in pieces:
        for wo in [w for w in job.work_orders if w.piece_lot_id == p.id]:
            if stop_before_last and mes.next_wo(db, wo) is None:
                continue
            if p.holder_partner_id is not None and not wo.is_outsourced:  # 사내 반입
                mv = mes.ship(db, wo, who)
                mes.receive_move(db, mv, ME, mv.qty, None)
            qty = mes.input_qty(db, wo)
            limit = mes.startable_qty(db, wo)
            if limit is not None:
                qty = min(qty, limit)
            # 외주 공정(예: 싸바리 외주처가 포장까지)은 그 외주처가 포털에서
            by = mes.Actor(user_id=None, partner_id=wo.partner_id) if wo.is_outsourced else ME
            mes.record_result(db, wo, by, input_qty=qty, good_qty=qty)


def seed_costing_demo(db: Session) -> list[str]:
    if db.scalar(select(SalesOrder.id).where(SalesOrder.customer_po == DEMO_PO_2)):
        return []
    first = db.scalar(
        select(SalesOrder).where(
            SalesOrder.status == "confirmed", SalesOrder.customer_po == DEMO_PO
        )
    )
    if first is None:
        return []
    box_line = next((ln for ln in first.lines if ln.demand_kind == "order"), None)
    if box_line is None:
        return []
    log: list[str] = []
    order = sales.create_order(
        db,
        {
            "customer_id": first.customer_id,
            "due_date": clock.today() + timedelta(days=7),
            "customer_po": DEMO_PO_2,
        },
    )
    sales.add_order_line(
        db,
        order,
        {
            "item_id": box_line.item_id,
            "qty": box_line.qty,
            "unit_price": box_line.unit_price,
            "quote_tier_id": box_line.quote_tier_id,
        },
    )
    release.confirm_and_release(db, order)
    job = db.scalar(select(Job).where(Job.order_id == order.id))
    assert job is not None
    finish_job(db, job)
    log.append(f"고객 발주 {order.code} → Job {job.code} 포장 완료 (M6 데모)")
    line = next(ln for ln in order.lines if ln.demand_kind == "order")
    stock = sum((f for _, f in shipping.free_lots(db, line.item_id)), ZERO)
    qty = min(line.qty, stock)
    sh = shipping.create_shipment(db, order, {line.id: qty}, vehicle="5톤 윙바디")
    shipping.load(db, sh)
    shipping.confirm(db, sh, None)
    log.append(f"출하 {sh.code} {qty:,.0f}EA 확정 (매출 {sh.lines[0].amount:,.0f}원)")
    month = period.month_of(clock.today())
    n = len(costing.build_settlements(db, month))
    log.append(f"{month} 정산서 {n}건 작성")
    return log
