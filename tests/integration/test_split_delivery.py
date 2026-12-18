"""분할 납품 (12/18): 인쇄는 한 번, 후공정은 납품 요청에 맞춰 Lot(하위 Job)으로."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock
from app.core.auth.service import create_user
from app.core.errors import BusinessError
from app.core.notify import Notification
from app.domain.costing import service as costing
from app.domain.costing.demo import ME, _plan, _receive_materials, finish_job
from app.domain.material import service as material
from app.domain.mes import service as mes
from app.domain.production import lots, planning
from app.domain.sales import release
from app.domain.sales import service as sales
from tests.integration import builder as b

pytestmark = pytest.mark.db

STEPS: list[b.Step] = [
    ("OP00", None, None),
    ("OP01", None, None),
    ("OP02", "UV", "V0001"),  # 코팅 외주
    ("OP05", None, None),
    ("OP06", None, None),
    ("OP07", None, None),
    ("OP08", None, None),
]


def test_split_delivery_flow(db: Session) -> None:
    w = b.world(db)
    box = b.product(w, "분할 납품 박스", steps=STEPS, sheet_item=w.paper)
    b.confirm(w, box)
    lay = b.layout(w, [(box, 4)], sheet_item=w.paper, name="분할 납품")
    b.design(w, box)
    o = b.order(w, [(box, 10000, 500)], layout_of={box.id: lay}, confirm_now=False)
    (line,) = [ln for ln in o.lines if ln.demand_kind == "order"]
    sales.update_order_line(db, o, line, {"split_delivery": True})
    release.confirm_and_release(db, o)
    (job,) = b.jobs_of(w, o)

    # 생산 확정: 작업지시 없이 확인 대기, 자재는 전체로
    assert job.status == "review" and job.work_orders == []
    assert material.requirements(db, job_id=job.id)
    with pytest.raises(BusinessError, match="인쇄 진행"):
        lots.create_lot(db, job, 100)

    # 영업 납품 요청
    due = clock.today() + timedelta(days=10)
    call = sales.request_delivery(db, o, line, D(1000), due, "이번에 1,000개")
    with pytest.raises(BusinessError, match="넘어요"):
        sales.request_delivery(db, o, line, D(9500), due)

    # 인쇄 진행: 소부·인쇄만 전체 수량
    made = lots.start_print(db, job)
    assert [w_.process_code for w_ in made] == ["OP00", "OP01"]
    assert job.status == "preparing" and made[1].planned_qty == job.input_sheets

    # 후공정 Lot: 납품 요청 연결
    sheets = lots.sheets_for(job, line.id, call.qty)
    assert sheets is not None and 250 <= sheets <= 300
    lot = lots.create_lot(db, job, sheets, call=call)
    assert lot.code == f"{job.code}-L1" and lot.parent_job_id == job.id
    # 탈지(Split)까지 Lot 작업지시, 접착·포장은 Split 때 개체 Lot으로 (지금 흐름 그대로)
    assert [w_.process_code for w_ in lot.work_orders] == ["OP02", "OP05", "OP06"]
    assert all(w_.planned_qty == sheets for w_ in lot.work_orders)
    assert lot.items[0].required_qty == 1000 and lot.items[0].expected_qty >= 1000
    assert lot.due_date == due and call.status == "planned" and call.job_id == lot.id
    coat = lot.work_orders[0]
    os = mes.os_of(db, coat)
    assert os is not None and os.qty == sheets
    # 인쇄한 시트를 쓰니 원지를 다시 빼지 않는다
    assert mes.material_needs(db, coat, D(sheets), D(sheets)) == {}

    # 모 Job 인쇄 전에는 착수 불가
    assert any("인쇄 미완료" in u for u in planning.start_conditions(db, lot.work_orders[0]))
    for w_ in job.work_orders:
        w_.status = "done"
    db.flush()
    assert not any("인쇄" in u for u in planning.start_conditions(db, lot.work_orders[0]))

    # 시트 한도, Lot의 Lot 금지
    with pytest.raises(BusinessError, match="남은 시트"):
        lots.create_lot(db, job, job.input_sheets)
    with pytest.raises(BusinessError, match="Lot에서"):
        lots.create_lot(db, lot, 10)
    lot2 = lots.create_lot(db, job, 100, due_date=due + timedelta(days=5))
    assert lot2.code == f"{job.code}-L2" and lots.assigned_sheets(db, job) == sheets + 100


def test_not_split_makes_work_orders(db: Session) -> None:
    w = b.world(db)
    box = b.product(w, "일반 박스", steps=STEPS, sheet_item=w.paper)
    b.confirm(w, box)
    lay = b.layout(w, [(box, 4)], sheet_item=w.paper, name="일반")
    b.design(w, box)
    o = b.order(w, [(box, 1000, 500)], layout_of={box.id: lay})
    (job,) = b.jobs_of(w, o)
    assert job.status != "review" and len(job.work_orders) == 5  # 탈지(Split)까지
    (line,) = [ln for ln in o.lines if ln.demand_kind == "order"]
    with pytest.raises(BusinessError, match="분할 납품"):
        sales.request_delivery(db, o, line, D(10), None)


def _split_job(w: b.World, name: str, qty: int = 4000):
    box = b.product(w, name, steps=STEPS, sheet_item=w.paper)
    b.confirm(w, box)
    lay = b.layout(w, [(box, 4)], sheet_item=w.paper, name=name)
    b.design(w, box)
    o = b.order(w, [(box, qty, 500)], layout_of={box.id: lay}, confirm_now=False)
    (line,) = [ln for ln in o.lines if ln.demand_kind == "order"]
    sales.update_order_line(w.db, o, line, {"split_delivery": True})
    release.confirm_and_release(w.db, o)
    (job,) = b.jobs_of(w, o)
    lots.start_print(w.db, job)
    return job


def _print(db: Session, job, defect: int = 0) -> None:
    _receive_materials(db, job)
    _plan(db, job)
    for wo in job.work_orders:
        qty = mes.input_qty(db, wo)
        loss = D(defect) if wo.process_code == "OP01" else D(0)
        mes.record_result(
            db, wo, ME, input_qty=qty, good_qty=qty - loss, defect_qty=loss,
            defect_reason="print" if loss else None,
        )  # fmt: skip


def test_parent_closes_when_printed_sheets_all_in(db: Session) -> None:
    """Lot은 인쇄 전에도 만든다. 인쇄 불량이면 마지막 Lot을 줄여 알리고, 인쇄 양품이 모두
    후공정에 투입되면 모 Job 종료. 원가: Lot = 인쇄 배부(투입 ÷ 양품) + 후공정 (12/18)."""
    w = b.world(db)
    # 양품 부족 알림 받을 생산관리 (빈 DB에도 있게: 앞 테스트가 남긴 사용자에 기대지 않는다)
    create_user(db, "split-plan", "생산관리", "test-password-1", roles=("planning",))
    job = _split_job(w, "분할 원가 박스")
    first = job.input_sheets // 2
    rest = job.input_sheets - first
    lot1 = lots.create_lot(db, job, first)  # 인쇄 전 (영업 요청)
    lot2 = lots.create_lot(db, job, rest)
    with pytest.raises(BusinessError, match="남은 시트"):
        lots.create_lot(db, job, 1)

    _print(db, job, defect=100)  # 인쇄 불량 100매
    assert lots.printed_sheets(db, job) == job.input_sheets - 100
    assert lot1.input_sheets == first and lot2.input_sheets == rest - 100  # 마지막 Lot 차감
    assert lot2.wip_qty == rest - 100
    assert all(w_.planned_qty == rest - 100 for w_ in lot2.work_orders)
    os = mes.os_of(db, lot2.work_orders[0])
    assert os is not None and os.qty == rest - 100
    assert db.scalars(select(Notification).where(Notification.kind == "job.split_short")).all()
    assert job.status == "running"  # 아직 후공정 투입 전

    finish_job(db, lot1)
    assert lots.lot_input(db, lot1) == first and job.status == "running"
    c1 = costing.job_cost(db, lot1)
    parent_print = costing.job_cost(db, job).common_total
    assert parent_print > 0
    want = parent_print * first / (job.input_sheets - 100)  # 투입 ÷ 인쇄 양품 (불량은 함께 진다)
    assert abs(c1.parent_share - want) <= len(c1.common)  # 요소별 반올림만
    assert any("인쇄 배부" in c.label for c in c1.common)
    assert c1.own_total > 0 and c1.items[0].final_qty > 0

    finish_job(db, lot2)
    assert job.status == "closed"  # 인쇄 양품이 모두 후공정에 들어갔다
    with pytest.raises(BusinessError):
        lots.create_lot(db, job, 1)

    pc = costing.job_cost(db, job)
    assert [c.job.id for c in pc.lots] == [lot1.id, lot2.id]
    assert pc.common_total == parent_print  # 모 Job 자신은 인쇄·자재 원가
    assert pc.grand_total == parent_print + sum((c.own_total for c in pc.lots), D(0))
    assert abs(pc.unassigned_share) <= 2  # 반올림만: 인쇄 원가는 Lot들이 모두 가져갔다


def test_manual_close_with_leftover_sheets(db: Session) -> None:
    """인쇄 양품이 남으면 생산관리가 [모 Job 종료]: 남은 시트는 손실, Lot들이 나눠 진다."""
    w = b.world(db)
    job = _split_job(w, "분할 수동 종료 박스")
    with pytest.raises(BusinessError, match="인쇄가 끝난"):
        lots.close_parent(db, job)
    _print(db, job)
    lot1 = lots.create_lot(db, job, 200)
    finish_job(db, lot1)
    assert job.status == "running"
    st = lots.sheet_status(db, job)
    assert st.used == 200 and st.left == job.input_sheets - 200
    assert lots.close_parent(db, job) == job.input_sheets - 200
    assert job.status == "closed"
    c1 = costing.job_cost(db, lot1)
    assert abs(c1.parent_share - costing.job_cost(db, job).common_total) <= len(c1.common)
