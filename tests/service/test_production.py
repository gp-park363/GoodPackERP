"""M3: 발주서 확정 → Job·MRP·발주서 → 공급사 회신(분할 확약) → 편성 가능일 → 일정 변경 → 입고.

통합 시나리오 (개발 계획 M3): 발주 → 포털 회신 → 편성 가능일 반영 → 일정 변경 시 납기 위험 알림.
"""

from datetime import timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core import clock
from app.core.errors import BusinessError, NotFoundError
from app.core.notify import Notification
from app.domain.masterdata.demo import seed_demo
from app.domain.material import service as mat
from app.domain.material.models import PurchaseOrder, PurchaseOrderLine, Requirement, StockLot
from app.domain.production import service as prod
from app.domain.production.demo import seed_production_demo
from app.domain.production.models import Job
from app.domain.sales import service as sales
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import SalesOrder

pytestmark = pytest.mark.db


@pytest.fixture
def m3(db: Session) -> Session:
    assert seed_demo(db)
    assert seed_sales_demo(db)
    assert seed_production_demo(db)
    assert seed_production_demo(db) == []  # 두 번 넣지 않는다
    return db


def _job(db: Session) -> Job:
    job = db.scalar(select(Job))
    assert job is not None
    return job


def _po(db: Session) -> PurchaseOrder:
    po = db.scalar(select(PurchaseOrder))
    assert po is not None
    return po


def test_confirm_creates_job_mrp_and_po(m3: Session) -> None:
    order = m3.scalar(select(SalesOrder))
    assert order is not None and order.status == "confirmed"
    job = _job(m3)
    assert job.code == f"{order.code}-J01" and job.layout.code == "L00105001201"
    assert {ji.item.code for ji in job.items} == {"F001050002300", "I001050005100"}
    assert [r.process_code for r in job.routing][:2] == ["OP00", "OP01"]
    assert all(not r.process.after_split for r in job.routing)
    assert "PP02" not in {t.task_code for t in job.prep_tasks}  # 판배열 = 판 구성
    reqs = mat.requirements(m3, job_id=job.id)
    sheets = [r for r in reqs if r.kind == "sheet"]  # 칼라합지: 원지 + 원단
    assert len(sheets) == 2
    assert all(r.gross_qty == job.input_sheets and r.action == "purchase" for r in sheets)
    # 판재도 발주서별 소요 (v1.4 3.10): 시트가 커서 하드롱 → RPL0002,
    # 재고·공급 단가가 없으면 '확인 필요'
    plates = [r for r in reqs if r.kind == "plate"]
    assert [(r.item.code, r.gross_qty, r.action) for r in plates] == [
        ("RPL0002", job.plates, "none")
    ]
    po = _po(m3)
    assert po.status == "sent" and po.partner.code == "V0004"
    assert len(po.lines) == 2
    line = po.lines[0]
    assert line.qty == job.input_sheets and line.unit_price == 180
    assert line.required_date == job.due_date - timedelta(days=7)  # type: ignore[operator]
    assert job.ready_date is None and job.status == "preparing"  # 확약 전
    assert m3.scalar(select(Notification).where(Notification.kind == "po.new"))


def test_portal_reply_split_then_schedule_change(m3: Session) -> None:
    po, job, today = _po(m3), _job(m3), clock.today()
    line = po.lines[0]
    me = mat.Actor(user_id=None, partner_id=po.partner_id)
    mat.mark_viewed(m3, po)
    assert line.status == "received"
    with pytest.raises(BusinessError, match="수량 합"):
        mat.accept(m3, po, line, [(D(10), today)], me)
    first = (line.qty / 2).to_integral_value()
    mat.accept(
        m3,
        po,
        line,
        [(first, today + timedelta(days=10)), (line.qty - first, today + timedelta(days=12))],
        me,
    )
    assert line.status == "confirmed" and len(line.deliveries) == 2
    assert job.ready_date is None  # 원단 라인이 아직 확약 전
    liner = po.lines[1]
    mat.accept(m3, po, liner, [(liner.qty, today + timedelta(days=8))], me)
    # 편성 가능일 = 누적이 총소요에 닿는 날(12일 뒤) + 준비 여유 0.5일 → 1일
    assert job.ready_date == today + timedelta(days=13)
    assert job.expected_done == today + timedelta(days=16)
    assert sales.order_flags(m3, job.order) == [] or "risk" not in sales.order_flags(m3, job.order)

    with pytest.raises(BusinessError, match="사유"):
        mat.change_schedule(m3, po, line, line.deliveries[1], today, None, me)
    late = mat.change_schedule(
        m3, po, line, line.deliveries[1], today + timedelta(days=19), "원지 수급 지연", me
    )
    assert late == [job.code]  # 예상 완료 23일 뒤 > 납기 21일 뒤
    assert "risk" in sales.order_flags(m3, job.order)
    assert line.deliveries[1].first_confirmed_date == today + timedelta(days=12)  # 최초 확약 유지
    assert [r.kind for r in line.replies] == ["accept", "change"]


def test_partner_isolation(m3: Session) -> None:
    po = _po(m3)
    with pytest.raises(NotFoundError):
        mat.get_po(m3, po.id, partner_id=po.partner_id + 999)
    other = mat.Actor(user_id=None, partner_id=po.partner_id + 999)
    with pytest.raises(NotFoundError):
        mat.accept(m3, po, po.lines[0], [(po.lines[0].qty, clock.today())], other)
    assert mat.portal_pos(m3, po.partner_id + 999) == []
    assert mat.portal_today(m3, po.partner_id).to_reply == list(po.lines)


def test_proxy_adjust_ship_and_receive(m3: Session) -> None:
    po, job, today = _po(m3), _job(m3), clock.today()
    line = po.lines[0]
    buyer = mat.Actor(user_id=None, method="phone", is_proxy=True)  # 전화 회신 대리 입력
    mat.request_adjust(
        m3, po, line, buyer, qty=None, on=today + timedelta(days=5), reason="재고 부족"
    )
    assert line.status == "adjust" and line.replies[-1].is_proxy
    assert line.replies[-1].method == "phone"
    mat.approve_adjust(m3, po, line, None)
    assert line.status == "confirmed" and line.deliveries[0].confirmed_date == today + timedelta(
        days=5
    )
    d = line.deliveries[0]
    mat.ship_notice(m3, po, line, d, buyer, shipped_on=today, qty=d.qty, supplier_lot="HK-77")
    assert line.status == "shipped" and mat.expected_receipts(m3) == [d]
    liner = po.lines[1]
    mat.accept(m3, po, liner, [(liner.qty, today + timedelta(days=3))], buyer)
    lot = mat.receive(m3, d, d.qty, None, received_on=today + timedelta(days=4))
    assert lot.lot_no.startswith("LT-") and lot.supplier_lot == "HK-77"
    assert line.status == "done" and po.status == "sent"  # 원단 라인이 남아 있다
    mat.receive(m3, liner.deliveries[0], liner.qty, None, received_on=today + timedelta(days=3))
    assert po.status == "closed"
    assert mat.on_hand(m3, line.item_id) == d.qty
    assert job.ready_date == today + timedelta(days=5)  # 입고일 + 1
    assert m3.scalar(select(StockLot.id))


def test_prep_task_status(m3: Session) -> None:
    job = _job(m3)
    task = job.prep_tasks[0]
    with pytest.raises(BusinessError, match="생략 사유"):
        prod.set_prep_status(m3, task, "skipped")
    prod.set_prep_status(m3, task, "done")
    assert task.done_at is not None


def test_stock_covers_next_order(m3: Session) -> None:
    """입고된 재고는 다음 발주서 소요량에서 먼저 충당한다 (가용 재고 = 보유 − 다른 Job 충당)."""
    sheet = m3.scalar(select(Requirement).where(Requirement.kind == "sheet"))
    assert sheet is not None
    # 그 원지의 발주 라인 (발주서가 여럿이면 순서가 정해져 있지 않다)
    line = m3.scalar(select(PurchaseOrderLine).where(PurchaseOrderLine.item_id == sheet.item_id))
    assert line is not None
    po = m3.get(PurchaseOrder, line.po_id)
    assert po is not None
    mat.accept(m3, po, line, [(line.qty, clock.today())], mat.Actor(user_id=None))
    mat.receive(m3, line.deliveries[0], line.qty, None)
    # 이 Job이 아직 투입 전이 아니라고 보지 않는다: 첫 Job의 충당분은 0이라 전량 가용
    assert mat.available(m3, sheet.item_id) == line.qty
