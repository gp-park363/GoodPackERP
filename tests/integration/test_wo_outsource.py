"""작업지시 외주 변경 (12/18): 생산 확정된 Job의 외주 공정을 자체로 돌리거나 업체를 바꾼다.

생산관리가 요청 → 영업(발주서 담당) 승인 때 지금 외주 발주를 취소하고 반영한다.
자재가 이미 외주처로 나갔거나 착수했으면 바꾸지 못한다.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock
from app.core.errors import BusinessError
from app.domain.mes import service as mes
from app.domain.mes.models import OutsourceOrder
from app.domain.production import changes
from tests.integration import builder as b

pytestmark = pytest.mark.db

STEPS: list[b.Step] = [
    ("OP00", None, None),
    ("OP01", None, None),
    ("OP02", "UVO_GLOSS", "V0001"),  # 코팅 외주 A코팅
    ("OP05", None, None),
    ("OP06", None, None),
    ("OP07", None, None),
]


def _coating_wo(db: Session):
    w = b.world(db)
    box = b.product(w, "외주 변경 박스", steps=STEPS, sheet_item=w.paper)
    b.confirm(w, box)
    lay = b.layout(w, [(box, 4)], sheet_item=w.paper, name="외주 변경")
    b.design(w, box)
    o = b.order(w, [(box, 1000, 500)], layout_of={box.id: lay})
    (job,) = b.jobs_of(w, o)
    wo = next(x for x in job.work_orders if x.process_code == "OP02")
    return w, job, wo


def test_change_partner_then_inhouse(db: Session) -> None:
    w, job, wo = _coating_wo(db)
    old = mes.os_of(db, wo)
    assert old is not None and old.partner_id == w.partner("V0001").id

    with pytest.raises(BusinessError, match="사유"):
        changes.request_wo_outsource(
            db, wo, is_outsourced=True, partner_id=w.partner("V0005").id, reason=""
        )
    with pytest.raises(BusinessError, match="같은 외주처"):
        changes.request_wo_outsource(
            db, wo, is_outsourced=True, partner_id=wo.partner_id, reason="x"
        )
    cr = changes.request_wo_outsource(
        db, wo, is_outsourced=True, partner_id=w.partner("V0005").id, reason="A코팅 일정 지연"
    )
    assert cr.kind == "wo_outsource" and changes.side_of(cr) == "sales"
    assert changes.pending_wo(db, job) == {wo.id: cr}
    assert wo.partner_id == w.partner("V0001").id  # 승인 전에는 그대로
    with pytest.raises(BusinessError, match="승인 대기"):
        changes.request_wo_outsource(db, wo, is_outsourced=False, partner_id=None, reason="x")

    msgs = changes.approve(db, cr)
    assert old.status == "cancelled" and wo.partner_id == w.partner("V0005").id
    new = mes.os_of(db, wo)
    assert new is not None and new.id != old.id and new.partner_id == w.partner("V0005").id
    assert any(old.code in m for m in msgs) and any(new.code in m for m in msgs)
    jr = next(r for r in job.routing if r.seq == wo.routing_seq)
    assert jr.partner_id == w.partner("V0005").id

    # 자체 생산으로
    cr2 = changes.request_wo_outsource(
        db, wo, is_outsourced=False, partner_id=None, reason="사내 코팅기 여유"
    )
    changes.approve(db, cr2)
    assert not wo.is_outsourced and wo.partner_id is None and mes.os_of(db, wo) is None
    assert new.status == "cancelled" and not jr.is_outsourced
    n = db.scalar(select(OutsourceOrder.id).where(OutsourceOrder.work_order_id == wo.id).limit(1))
    assert n is not None  # 취소한 발주 기록은 남는다


def test_blocked_after_start(db: Session) -> None:
    w, _job, wo = _coating_wo(db)
    wo.status = "working"
    with pytest.raises(BusinessError, match="착수 전"):
        changes.request_wo_outsource(db, wo, is_outsourced=False, partner_id=None, reason="x")
    wo.status = "waiting"
    inhouse = next(x for x in _job.work_orders if x.process_code == "OP01")
    with pytest.raises(BusinessError, match="이미 자체 생산"):
        changes.request_wo_outsource(db, inhouse, is_outsourced=False, partner_id=None, reason="x")
    split = next(x for x in _job.work_orders if x.process_code == "OP06")
    with pytest.raises(BusinessError, match="Split"):
        changes.request_wo_outsource(
            db, split, is_outsourced=True, partner_id=w.partner("V0005").id, reason="x"
        )


def test_inhouse_to_outsource(db: Session) -> None:
    """자체 생산 → 외주 (12/23): 영업 승인 때 작업계획에서 빼고 외주 발주를 만든다."""
    from app.domain.production.models import WorkPlan

    w, job, _ = _coating_wo(db)
    die = next(x for x in job.work_orders if x.process_code == "OP05")
    assert not die.is_outsourced and mes.os_of(db, die) is None
    db.add(WorkPlan(work_order_id=die.id, plan_date=clock.today(), shift="night"))
    db.flush()
    cr = changes.request_wo_outsource(
        db, die, is_outsourced=True, partner_id=w.partner("V0005").id, reason="톰슨기 고장"
    )
    assert "자체 생산 → 외주" in cr.summary and changes.side_of(cr) == "sales"
    msgs = changes.approve(db, cr)
    assert die.is_outsourced and die.partner_id == w.partner("V0005").id
    os = mes.os_of(db, die)
    assert os is not None and os.partner_id == w.partner("V0005").id
    assert db.scalar(select(WorkPlan).where(WorkPlan.work_order_id == die.id)) is None
    assert any("작업계획에서 뺐어요" in m for m in msgs) and any(os.code in m for m in msgs)
    jr = next(r for r in job.routing if r.seq == die.routing_seq)
    assert jr.is_outsourced and jr.partner_id == die.partner_id
