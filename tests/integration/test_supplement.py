"""부족분 추가 생산(보충 Job)·부족 마감 (12/18)."""

from __future__ import annotations

from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock
from app.core.errors import BusinessError
from app.domain.costing import service as costing
from app.domain.costing.demo import finish_job
from app.domain.material.models import StockLot
from app.domain.mes.models import PieceLot
from app.domain.production import lots, supplement
from app.domain.sales import service as sales
from app.domain.shipping import service as shipping
from tests.integration import builder as b
from tests.integration.test_split_delivery import STEPS, _split_job

pytestmark = pytest.mark.db


def test_supplement_job_cost_and_short_close(db: Session) -> None:
    w = b.world(db)
    box = b.product(w, "보충 박스", steps=STEPS, sheet_item=w.paper)
    b.confirm(w, box)
    lay = b.layout(w, [(box, 4)], sheet_item=w.paper, name="보충")
    b.design(w, box)
    o = b.order(w, [(box, 1000, 500)], layout_of={box.id: lay})
    (job,) = b.jobs_of(w, o)
    (line,) = [ln for ln in o.lines if ln.demand_kind == "order"]
    finish_job(db, job)
    before = supplement.line_supply(db, line)
    assert before.made > 0 and before.coming == 0

    with pytest.raises(BusinessError, match="사유"):
        supplement.create_supplement(db, job, line, D(300), " ")
    sup = supplement.create_supplement(db, job, line, D(300), "인쇄 불량 300개")
    assert sup.code == f"{job.code}-R1" and sup.supplement_of_id == job.id
    assert sup.status == "preparing" and sup.layout_id == job.layout_id
    assert [r.process_code for r in sup.routing] == [r.process_code for r in job.routing]
    assert [w_.process_code for w_ in sup.work_orders] == [r.process_code for r in sup.routing]
    (ji,) = sup.items
    assert ji.required_qty == 300 and ji.expected_qty >= 300
    assert sup.input_sheets < job.input_sheets
    assert supplement.line_supply(db, line).coming == ji.expected_qty
    assert supplement.root_of(db, sup) is job

    # 일부 출하 → 보충 Job 진행 중이면 부족 마감 못 함
    sh = shipping.create_shipment(db, o, {line.id: D(500)})
    shipping.load(db, sh)
    shipping.confirm(db, sh, None)
    with pytest.raises(BusinessError, match="진행 중인 Job"):
        sales.short_close_line(db, o, line, "고객 합의")

    # 보충 Job 완료 → 원가 확정: 보충분 재고 단가 = 원 Job 개당 원가, 넘는 부분 = 손실
    finish_job(db, sup)
    month = f"{clock.today():%Y-%m}"
    costing.fix_costs(db, month)
    base = costing.orig_unit(db, sup, box.id)
    piece = db.scalar(select(PieceLot).where(PieceLot.job_id == sup.id))
    assert piece is not None and base is not None
    stock = db.scalar(select(StockLot).where(StockLot.lot_no == piece.code))
    assert stock is not None and stock.unit_cost == base
    sup_cost = costing.job_cost(db, sup).items[0]
    assert sup_cost.unit_cost > base  # 소량 보충이라 개당 원가가 높다
    rows = costing.supplement_losses(db, month)
    assert [r.ref for r in rows] == [sup.code]
    assert abs(rows[0].amount - (sup_cost.total - base * sup_cost.final_qty)) <= 1
    assert any(r.kind == "supplement" for r in costing.losses(db, month))

    # 부족 마감: 출하한 500개로 라인 끝
    assert sales.short_close_line(db, o, line, "고객 500개로 마감 합의") == 500
    assert line.status == "shipped" and line.short_closed_at is not None
    with pytest.raises(BusinessError):
        sales.short_close_line(db, o, line, "다시")


def test_supplement_of_split_delivery_is_plain_job(db: Session) -> None:
    w = b.world(db)
    parent = _split_job(w, "분할 보충 박스")
    (line,) = [ji.order_line for ji in parent.items]
    sup = supplement.create_supplement(db, parent, line, D(200), "후공정 불량")
    assert not lots.is_split_delivery(sup) and sup.status == "preparing"
    assert sup.work_orders  # 분할 확인 대기 없이 바로 작업지시
    assert {w_.process_code for w_ in sup.work_orders} >= {"OP00", "OP01", "OP05"}
    lot = lots.create_lot(db, parent, 100)
    assert supplement.root_of(db, lot) is parent
    sup2 = supplement.create_supplement(db, lot, line, D(50), "Lot 불량")
    assert sup2.supplement_of_id == parent.id and sup2.code == f"{parent.code}-R2"


def test_supplement_waits_for_original_fix(db: Session) -> None:
    """원 Job이 안 끝났으면 보충 Job이 먼저 끝나도 확정하지 않고, 원 Job 확정 때 함께 (12/18)."""
    w = b.world(db)
    box = b.product(w, "보충 대기 박스", steps=STEPS, sheet_item=w.paper)
    b.confirm(w, box)
    lay = b.layout(w, [(box, 4)], sheet_item=w.paper, name="보충 대기")
    b.design(w, box)
    o = b.order(w, [(box, 1000, 500)], layout_of={box.id: lay})
    (job,) = b.jobs_of(w, o)
    (line,) = [ln for ln in o.lines if ln.demand_kind == "order"]
    sup = supplement.create_supplement(db, job, line, D(300), "인쇄 불량")
    finish_job(db, sup)  # 보충 Job이 먼저 끝났다
    month = f"{clock.today():%Y-%m}"
    assert costing.fix_costs(db, month) == 0
    assert not costing.orig_fixed(db, sup)

    finish_job(db, job)
    assert costing.fix_costs(db, month) == 2  # 원 Job → 보충 Job 순서로 함께
    assert costing.orig_fixed(db, sup)
    piece = db.scalar(select(PieceLot).where(PieceLot.job_id == sup.id))
    assert piece is not None
    stock = db.scalar(select(StockLot).where(StockLot.lot_no == piece.code))
    assert stock is not None and stock.unit_cost == costing.orig_unit(db, sup, box.id)
    assert [r.ref for r in costing.supplement_losses(db, month)] == [sup.code]


def test_supplement_needs_production_lead_approval(db: Session) -> None:
    """생산관리 요청 → 생산리더 승인 때 보충 Job, 반려면 없음 (12/18)."""
    from app.domain.production import changes

    w = b.world(db)
    box = b.product(w, "보충 승인 박스", steps=STEPS, sheet_item=w.paper)
    b.confirm(w, box)
    lay = b.layout(w, [(box, 4)], sheet_item=w.paper, name="보충 승인")
    b.design(w, box)
    o = b.order(w, [(box, 1000, 500)], layout_of={box.id: lay})
    (job,) = b.jobs_of(w, o)
    (line,) = [ln for ln in o.lines if ln.demand_kind == "order"]
    with pytest.raises(BusinessError, match="사유"):
        changes.request_supplement(db, job, line, D(300), "")
    cr = changes.request_supplement(db, job, line, D(300), "인쇄 불량")
    assert changes.approver_perm(cr) == "production.change.approve"
    assert changes.pending_supplements(db, job) == [cr]
    assert supplement.supplements_of(db, job) == []
    with pytest.raises(BusinessError, match="승인 대기"):
        changes.request_supplement(db, job, line, D(100), "또")
    changes.reject(db, cr, "재고로 충당")
    assert supplement.supplements_of(db, job) == []

    cr2 = changes.request_supplement(db, job, line, D(300), "인쇄 불량")
    msgs = changes.approve(db, cr2)
    (sup,) = supplement.supplements_of(db, job)
    assert sup.code in msgs[0] and sup.items[0].required_qty == 300
