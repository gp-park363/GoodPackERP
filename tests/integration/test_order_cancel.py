"""고객 발주 전체 취소 (12/18): 영향 확인 → 생산리더 승인, 영업리더 알림, 출하 있으면 막기, 정리."""

from __future__ import annotations

from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import BusinessError
from app.core.notify import Notification
from app.domain.costing.demo import finish_job
from app.domain.production import changes, lots, supplement
from app.domain.sales import service as sales
from app.domain.shipping import service as shipping
from tests.integration import builder as b
from tests.integration.test_split_delivery import STEPS, _split_job

pytestmark = pytest.mark.db


def _order(w: b.World, name: str, qty: int = 1000):
    box = b.product(w, name, steps=STEPS, sheet_item=w.paper)
    b.confirm(w, box)
    lay = b.layout(w, [(box, 4)], sheet_item=w.paper, name=name)
    b.design(w, box)
    o = b.order(w, [(box, qty, 500)], layout_of={box.id: lay})
    (job,) = b.jobs_of(w, o)
    return o, job


def test_released_order_cancel_needs_lead_approval(db: Session) -> None:
    w = b.world(db)
    o, job = _order(w, "취소 승인 박스")
    assert sales.order_released(o)
    with pytest.raises(BusinessError, match="생산리더 승인"):
        sales.cancel_order(db, o, "고객 취소")
    impact = sales.cancel_impact(db, o)
    assert any(f"{job.code} 취소" in i for i in impact)
    assert any("외주 발주" in i for i in impact)  # 코팅 외주

    with pytest.raises(BusinessError, match="사유"):
        changes.request_cancel_order(db, o, " ")
    cr = changes.request_cancel_order(db, o, "고객 사정")
    assert cr.payload["impact"] == impact
    assert changes.approver_perm(cr) == "production.change.approve"
    assert o.status == "confirmed" and job.status != "cancelled"  # 승인 전엔 그대로
    with pytest.raises(BusinessError, match="승인 대기"):
        changes.request_cancel_order(db, o, "또")

    changes.approve(db, cr)
    assert o.status == "cancelled" and job.status == "cancelled"
    from app.domain.mes import service as mes

    oss = [mes.os_of(db, x) for x in job.work_orders if x.is_outsourced]
    assert oss and all(os is None for os in oss)  # 취소된 외주 발주는 os_of에서 빠진다
    # 준비 작업: 발주 전이면 생략
    assert all(t.status in ("done", "skipped") or t.ordered_at for t in job.prep_tasks)


def test_shipped_order_cannot_be_cancelled(db: Session) -> None:
    w = b.world(db)
    o, job = _order(w, "출하 취소 박스")
    finish_job(db, job)
    (line,) = [ln for ln in o.lines if ln.demand_kind == "order"]
    sh = shipping.create_shipment(db, o, {line.id: D(100)})
    shipping.load(db, sh)
    shipping.confirm(db, sh, None)
    blocks = sales.cancel_blocks(db, o)
    assert blocks and "부족 마감" in blocks[0]
    with pytest.raises(BusinessError, match="부족 마감"):
        changes.request_cancel_order(db, o, "고객 취소")
    with pytest.raises(BusinessError, match="부족 마감"):
        sales.cancel_order(db, o, "고객 취소", approved=True)


def test_cancel_cleans_split_lots_requests_and_split_after(db: Session) -> None:
    """분할 납품: 모 Job·Lot 취소, 납품 요청·승인 대기 요청 정리."""
    w = b.world(db)
    parent = _split_job(w, "취소 분할 박스")
    o = parent.order
    (line,) = [ji.order_line for ji in parent.items]
    call = sales.request_delivery(db, o, line, D(500), None)
    lot = lots.create_lot(db, parent, 100)
    sup_cr = changes.request_supplement(db, parent, line, D(100), "불량")
    impact = sales.cancel_impact(db, o)
    assert any("납품 요청 1건" in i for i in impact)
    assert any("승인 대기 중인 변경 요청 1건" in i for i in impact)
    cr = changes.request_cancel_order(db, o, "고객 취소")
    changes.approve(db, cr)
    assert parent.status == "cancelled" and lot.status == "cancelled"
    assert call.status == "cancelled" and sup_cr.status == "withdrawn"
    assert supplement.supplements_of(db, parent) == []


def test_split_job_after_cancel_stops_piece_work(db: Session) -> None:
    """Split 뒤 Job: 포장 전 작업지시 중단."""
    from app.domain.mes import service as mes
    from app.domain.production.order_cancel import stop_split_job

    w = b.world(db)
    _o, job = _order(w, "Split 중단 박스")
    finish_job(db, job)
    # 포장 전 상태를 흉내: 개체 작업지시 하나를 대기로
    piece_wos = [x for x in job.work_orders if x.piece_lot_id is not None]
    assert piece_wos
    piece_wos[-1].status = "waiting"
    db.flush()
    out = stop_split_job(db, job, "고객 취소")
    assert piece_wos[-1].status == "cancelled" and any("중단" in m for m in out)
    os = mes.os_of(db, piece_wos[-1])
    assert os is None or os.status == "done"  # 취소된 외주 발주는 os_of에서 빠진다


def test_unreleased_order_cancels_directly_and_sales_lead_told(db: Session) -> None:
    w = b.world(db)
    box = b.product(w, "미확정 취소 박스", steps=STEPS, sheet_item=w.paper)
    b.confirm(w, box)
    lay = b.layout(w, [(box, 4)], sheet_item=w.paper, name="미확정")
    o = b.order(w, [(box, 1000, 500)], layout_of={box.id: lay}, confirm_now=False)
    assert not sales.order_released(o)
    sales.cancel_order(db, o, "고객 취소")
    assert o.status == "cancelled"
    # 영업리더 알림은 요청·승인 때 (역할 사용자가 없으면 보내지 않는다)
    kind = Notification.kind == "order.cancel_info"
    assert db.scalars(select(Notification).where(kind)).all() == []


def test_cancel_losses_list_what_is_left_to_decide(db: Session) -> None:
    """고객 발주 상세 › 취소 손실 (12/23): 처리 대기 원지 발주, 보낸 뒤 취소한 외주."""
    from app.domain.costing import service as costing
    from app.domain.mes import service as mes

    w = b.world(db)
    o, job = _order(w, "정할 것 박스")
    for wo in job.work_orders:
        os = mes.os_of(db, wo)
        if os is not None and os.status == "draft":
            mes.send_os(db, os)
    changes.approve(db, changes.request_cancel_order(db, o, "고객 사정"))
    got = costing.order_cancel_losses(db, o)
    labels = [p.label for p in got.pending]
    assert any(x.startswith("발주 PO-") for x in labels)
    assert any(x.startswith("외주 OS-") for x in labels)
    assert got.rows == [] and got.total == 0  # 실적 전 취소: 확정 손실 없음
