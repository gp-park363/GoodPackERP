"""분할 납품 (12/18): 인쇄는 한 번, 후공정은 납품 요청에 맞춰 Lot(하위 Job)으로."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy.orm import Session

from app.core import clock
from app.core.errors import BusinessError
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
