"""M6: 출하(지시·적재·확정 = 매출) → Job 원가·배부 → 견적 대비 실제 → 정산 → 월 마감·잠금 → 손익.

통합 시나리오 19·20, 12.2 배부 예시 (개발 계획 M6) 를 서비스 수준에서 확인한다.
"""

from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.calc.allocation import allocate
from app.core import clock
from app.core.errors import BusinessError
from app.domain.costing import period
from app.domain.costing import service as costing
from app.domain.costing.demo import finish_job, seed_costing_demo
from app.domain.costing.models import CostSnapshot
from app.domain.masterdata.demo import seed_demo
from app.domain.material.models import StockLot
from app.domain.mes import service as mes
from app.domain.production.demo import seed_production_demo
from app.domain.production.models import Job
from app.domain.production.plan_demo import seed_planning_demo
from app.domain.sales.demo import seed_sales_demo
from app.domain.shipping import service as shipping
from app.domain.shipping.models import Shipment

pytestmark = pytest.mark.db


@pytest.fixture
def done_job(db: Session) -> Job:
    assert seed_demo(db)
    assert seed_sales_demo(db)
    assert seed_production_demo(db)
    assert seed_planning_demo(db)
    job = db.scalar(select(Job))
    assert job is not None
    finish_job(db, job)
    return job


def test_allocation_example_12_2() -> None:
    """설계서 12.2: 공동원가 400만원, 면적 75:25 → 300만·100만 → 1,500원·250원/EA."""
    box, ins = allocate(D(4_000_000), [D(75), D(25)])
    assert (box, ins) == (D(3_000_000), D(1_000_000))
    assert box / 2000 == 1500 and ins / 4000 == 250


def test_job_cost_and_allocation(done_job: Job, db: Session) -> None:
    cost = costing.job_cost(db, done_job)
    assert cost.done and cost.basis == "sheet"  # 조 수 (변경 검토 2.6)
    els = {c.element for c in cost.common}
    assert {"material", "plate", "process", "outsource"} <= els
    # 코팅 외주: 받은 수량 × 40원, 최소 정산 50,000원 → 최소 정산 적용
    coat = next(c for c in cost.common if c.element == "outsource" and "코팅" in c.label)
    assert coat.amount == 50000 and "최소 정산" in coat.label
    # 배부액 합계 = 공동원가. 같은 판 속지(부속품)는 0, 몫은 박스에 모두
    assert sum(i.allocated for i in cost.items) == cost.common_total
    box, ins = sorted(cost.items, key=lambda i: i.ji.up)
    assert box.ratio == 1 and ins.ratio == 0 and ins.allocated == 0
    assert box.compare_allocated is None  # 같은 품목만 앉힌 판은 단 면적 비교 없음
    # 박스 완제품 원가 = (배부액 + 접착·조립·포장) ÷ 완성 양품. 속지 몫은 이미 배부액에 있어
    # 속지 Lot 단가는 0원이다 (변경 검토 2.6)
    assert box.unit_cost == (box.total / box.final_qty).quantize(D("0.0001"))
    assert ins.split_unit == 0
    assert sum(c.amount for c in box.lines if c.element == "component") == 0


def test_ship_confirm_is_revenue(done_job: Job, db: Session) -> None:
    order = done_job.order
    line = next(ln for ln in order.lines if ln.demand_kind == "order")
    ready = [r for r in shipping.ready_lines(db) if r.line.id == line.id]
    assert ready and ready[0].can_ship > 0
    qty = ready[0].can_ship
    sh = shipping.create_shipment(db, order, {line.id: qty})
    # 기본값은 이 라인 몫 재고 전부 (12/23): 고객 발주를 넘는 몫은 무상, 금액은 납품수량만
    billed = min(qty, line.qty)
    assert sh.lines[0].qty == billed and sh.lines[0].free_qty == qty - billed
    assert sh.code.startswith("SH-") and sh.lines[0].amount == costing.won(billed * line.unit_price)
    with pytest.raises(BusinessError, match="적재"):
        shipping.confirm(db, sh, None)
    lot = sh.lines[0].picks[0].lot
    with pytest.raises(BusinessError, match="할당한 Lot이 아니에요"):
        shipping.load(db, sh, "LT-NOPE")
    shipping.load(db, sh, lot.lot_no)  # 스캔 적재
    before = lot.qty
    shipping.confirm(db, sh, None)
    assert lot.qty == before - qty and sh.status == "confirmed"
    assert sh.lines[0].cost_amount and sh.lines[0].cost_amount > 0
    month = period.month_of(clock.today())
    # 매출 = 출하 금액 + 명세서의 개발비 (견적에서 정한 별도 청구 준비비가 저절로 들어감, 12/24)
    charges = sum((c.amount for c in sh.charges), D(0))
    assert costing.revenue(db, month) == sh.lines[0].amount + charges
    rows = costing.pnl(db, month, "order")
    assert rows[0].revenue == sh.lines[0].amount + charges and rows[0].margin is not None
    # 견적 대비 실제: 견적 구간이 있는 라인은 두 쪽 모두 나온다
    cmp = costing.compare_line(db, line, costing.job_cost(db, done_job))
    assert cmp.quote["total"] > 0 and cmp.actual["total"] > 0


def test_settlement_and_month_close(done_job: Job, db: Session) -> None:
    month = period.month_of(clock.today())
    ss = costing.build_settlements(db, month)
    kinds = {(s.kind, s.partner.code) for s in ss}
    assert ("outsource", "V0001") in kinds and any(k == "sheet" for k, _ in kinds)
    coat = next(s for s in ss if s.partner.code == "V0001")
    assert coat.amount == 50000 and coat.lines[0].note == "최소 정산 적용"
    mc = costing.month_close(db, month)
    with pytest.raises(BusinessError, match="앞 단계"):
        costing.finish_step(db, mc, "settle", None)
    costing.finish_step(db, mc, "sales", None)
    with pytest.raises(BusinessError, match="정산서"):
        costing.finish_step(db, mc, "settle", None)
    for s in ss:
        costing.confirm_settlement(db, s)
    costing.finish_step(db, mc, "settle", None)
    costing.finish_step(db, mc, "count", None, "부자재 실사 이상 없음")
    costing.finish_step(db, mc, "cost", None)
    snap = db.scalar(select(CostSnapshot).where(CostSnapshot.job_id == done_job.id))
    assert snap is not None and snap.unit_cost > 0
    fg = db.scalar(
        select(StockLot).where(
            StockLot.unit_cost.is_not(None), StockLot.lot_no.like(f"{done_job.code}-S%")
        )
    )
    assert fg is not None
    costing.finish_step(db, mc, "lock", None)
    # 잠긴 달에는 실적·출하를 못 한다
    order = done_job.order
    line = next(ln for ln in order.lines if ln.demand_kind == "order")
    sh = shipping.create_shipment(db, order, {line.id: D(1)})
    shipping.load(db, sh)
    with pytest.raises(BusinessError, match="마감 잠금"):
        shipping.confirm(db, sh, None)
    costing.unlock(db, mc, "출하 누락분 반영")
    shipping.confirm(db, sh, None)
    assert db.scalar(select(Shipment).where(Shipment.status == "confirmed")) is sh


def test_demo_seed(db: Session) -> None:
    assert seed_demo(db)
    assert seed_sales_demo(db)
    assert seed_production_demo(db)
    assert seed_planning_demo(db)
    log = seed_costing_demo(db)
    assert any("출하" in x for x in log)
    assert seed_costing_demo(db) == []  # 두 번 넣지 않는다
    first = db.scalar(select(Job).order_by(Job.id))
    assert first is not None and first.status not in ("split",)  # 기존 데모 Job은 그대로
    assert mes.result_of(db, first.work_orders[0]) is None
