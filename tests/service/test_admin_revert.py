"""관리 › 문서 되돌리기 (관리자 처리, 12/24 묶음 5).

1순위 동작마다: 되돌린 뒤 다시 앞으로 진행된다, 뒤 단계가 있으면 막힌다.
"""

from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock
from app.core.activity import ActivityLog
from app.core.audit import AuditLog
from app.core.auth.models import AppUser
from app.core.auth.permissions import has
from app.core.auth.service import create_user
from app.core.errors import BusinessError
from app.core.notify import Notification
from app.domain.costing import period
from app.domain.costing import service as costing
from app.domain.costing.demo import finish_job
from app.domain.masterdata import service as md
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Item, Layout
from app.domain.material import service as mat
from app.domain.mes.models import WorkResult
from app.domain.production import planning
from app.domain.production.demo import seed_production_demo
from app.domain.production.models import Job
from app.domain.production.plan_demo import seed_planning_demo
from app.domain.progress import docs, revert
from app.domain.sales import request as rq
from app.domain.sales import service as sales
from app.domain.sales.demo import seed_sales_demo
from app.web.erp import audit_view
from tests.integration import builder as b
from tests.service.test_masterdata_web import client, login_as, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db
BOX = "F001050002300"


@pytest.fixture
def demo(db: Session) -> Session:
    seed_demo(db)
    seed_sales_demo(db)
    return db


@pytest.fixture
def asker(db: Session) -> AppUser:
    # make_user(커밋)를 쓰면 끝날 때 지우는 쪽이 이 트랜잭션에 막힌다
    return create_user(db, f"revert-{clock.now().timestamp()}", "요청 담당", "test-password-1")


def _doc(db: Session, entity: str, obj: Any) -> docs.Doc:
    return docs.doc_of(db, entity, obj)


def _option(db: Session, entity: str, obj: Any, key: str) -> revert.Option:
    found = [o for o in revert.options(db, _doc(db, entity, obj)) if o.key == key]
    assert found, f"{key} 없음: {[o.key for o in revert.options(db, _doc(db, entity, obj))]}"
    return found[0]


def _run(db: Session, entity: str, obj: Any, key: str, asker: AppUser) -> revert.Option:
    return revert.run(db, _doc(db, entity, obj), key, "담당자 요청", asker.id)


def _box(db: Session) -> Item:
    item = db.scalar(select(Item).where(Item.code == BOX))
    assert item is not None
    return item


# ================================================================ 공통 규칙


def test_reason_requester_and_records(demo: Session, asker: AppUser) -> None:
    lay = demo.scalar(select(Layout).where(Layout.status == "confirmed"))
    assert lay is not None
    md.stop_layout(demo, lay)
    doc = _doc(demo, "layout", lay)
    with pytest.raises(BusinessError, match="사유"):
        revert.run(demo, doc, "layout.unstop", " ", asker.id)
    with pytest.raises(BusinessError, match="요청한 사람"):
        revert.run(demo, doc, "layout.unstop", "요청", None)
    with pytest.raises(BusinessError, match="할 수 없는 처리"):
        revert.run(demo, doc, "order.unconfirm", "요청", asker.id)
    opt = revert.run(demo, doc, "layout.unstop", "고객이 다시 쓴대요", asker.id)
    assert lay.status == "confirmed" and (opt.before, opt.after) == ("중지", "확정")
    log = demo.scalar(
        select(AuditLog).where(AuditLog.action == "admin_revert", AuditLog.entity_id == lay.id)
    )
    assert log is not None and "관리자 처리" in (log.summary or "")
    assert "고객이 다시 쓴대요" in (log.summary or "") and asker.name in (log.summary or "")
    note = demo.scalar(select(Notification).where(Notification.recipient_user_id == asker.id))
    assert note is not None and note.title.startswith("[관리자 처리] 판 구성")
    assert revert.options(demo, _doc(demo, "layout", lay)) == []  # 이제 할 것이 없다


def test_every_action_has_a_document_kind_and_label() -> None:
    for a in revert.ACTIONS:
        assert a.entity in docs.KINDS, a.key
    assert "admin_revert" in audit_view.ACTION
    # 문서 조회 권한만으로는 되돌리지 못한다 (시스템 관리자는 *로 갖는다)
    assert not has({"admin.docs"}, "admin.docs.revert") and has({"*"}, "admin.docs.revert")
    assert not has({"*.view"}, "admin.docs.revert")


# ================================================================ 견적


def test_quote_back_to_sent(demo: Session, asker: AppUser) -> None:
    box = _box(demo)
    q = sales.create_quote(demo, {"customer_id": box.customer_id})
    ln = sales.add_quote_line(demo, q, box.id, tiers="1000")
    o = sales.quote_to_order(demo, q, {ln.id: ln.tiers[0].id})
    assert q.status == "won"
    opt = _option(demo, "quote", q, "quote.reopen")
    assert opt.blockers and o.code in opt.blockers[0]
    sales.cancel_order(demo, o, "고객 보류")
    assert _option(demo, "quote", q, "quote.reopen").blockers == []
    _run(demo, "quote", q, "quote.reopen", asker)
    assert q.status == "sent"
    again = sales.quote_to_order(demo, q, {ln.id: ln.tiers[0].id})  # 다시 앞으로
    assert again.id != o.id and q.status == "won"


# ================================================================ 디자인 의뢰


def test_request_unstop_and_return(demo: Session, asker: AppUser) -> None:
    box = _box(demo)
    due = {"due_date": clock.today() + timedelta(days=9)}
    req = rq.create_from_items(demo, box.customer_id, [box.id], due)
    rq.submit(demo, req)
    rq.stop(demo, req, "고객 보류")
    opt = _option(demo, "design_request", req, "request.unstop")
    assert opt.after == "의뢰" and opt.blockers == []
    # 같은 제품으로 다른 의뢰가 진행 중이면 막는다
    other = rq.create_from_items(demo, box.customer_id, [box.id], due)
    assert "진행 중인 의뢰" in _option(demo, "design_request", req, "request.unstop").blockers[0]
    rq.stop(demo, other)
    _run(demo, "design_request", req, "request.unstop", asker)
    assert req.status == "submitted"
    log = demo.scalar(
        select(ActivityLog)
        .where(ActivityLog.entity == "design_request", ActivityLog.entity_id == req.id)
        .where(ActivityLog.content.like("관리자 처리%"))
    )
    assert log is not None and "중지 → 의뢰" in log.content

    # 접수한 의뢰 → 보완 요청 (디자인 작업 시작 전만)
    rq.accept(demo, req)
    _run(demo, "design_request", req, "request.return", asker)
    assert req.status == "returned" and req.return_reason == "담당자 요청"
    rq.submit(demo, req)  # 다시 앞으로
    designer = create_user(
        demo, f"revert-d-{clock.now().timestamp()}", "디자인 담당", "test-password-1",
        roles=("design",),
    )  # fmt: skip
    rq.accept_and_start(demo, req, designer.id)
    assert req.status == "working"
    opt = _option(demo, "design_request", req, "request.return")
    assert "디자인 작업" in opt.blockers[0]


def test_dieline_request_unstop(demo: Session, asker: AppUser) -> None:
    """칼선 의뢰 다시 진행 (12/29): 같은 칼선이 다른 진행 중 칼선 의뢰에 있으면 막는다."""
    box = _box(demo)
    q = sales.create_quote(demo, {"customer_id": box.customer_id})
    ln = sales.add_quote_line(demo, q, box.id, tiers="1000")
    due = {"due_date": clock.today() + timedelta(days=9)}
    req = rq.create_dieline_request(demo, q, [ln.id], due)
    rq.submit(demo, req)
    rq.stop(demo, req, "고객 보류")
    opt = _option(demo, "design_request", req, "request.unstop")
    assert opt.after == "의뢰" and opt.blockers == []
    other = rq.create_dieline_request(demo, q, [ln.id], due)  # 같은 견적 = 같은 칼선
    assert other.items[0].dieline_set_id == req.items[0].dieline_set_id
    blockers = _option(demo, "design_request", req, "request.unstop").blockers
    assert any(req.items[0].dieline_set.code in b_ for b_ in blockers)
    rq.stop(demo, other)
    _run(demo, "design_request", req, "request.unstop", asker)
    assert req.status == "submitted"


# ================================================================ 디자인


def _fixed_design(db: Session) -> Any:
    d = sales.create_design(db, {"item_id": _box(db).id, "due_date": clock.today()})
    sales.send_proof(db, d)
    sales.reply_proof(db, d, "confirmed", replied_by="담당")
    sales.fix_design(db, d)
    return d


def test_design_unfix_and_unstop(demo: Session, asker: AppUser) -> None:
    d = _fixed_design(demo)
    opt = _option(demo, "design", d, "design.unfix")
    assert opt.after == "컨펌 완료" and opt.blockers == []
    _run(demo, "design", d, "design.unfix", asker)
    assert d.status == "confirmed" and d.fixed_at is None
    sales.fix_design(demo, d)  # 다시 앞으로
    assert d.status == "fixed"
    sales.transition_design(demo, d, "stop")
    assert _option(demo, "design", d, "design.unstop").after == "확정"
    _run(demo, "design", d, "design.unstop", asker)
    assert d.status == "fixed"
    # 더 새 버전이 있으면 막는다
    sales.transition_design(demo, d, "stop")
    newer = sales.create_design(demo, {"item_id": d.item_id, "due_date": clock.today()})
    assert newer.version > d.version
    assert "더 새 버전" in _option(demo, "design", d, "design.unstop").blockers[0]


# ================================================================ 고객 발주


def test_order_unconfirm(db: Session, asker: AppUser) -> None:
    w = b.world(db)
    bd = b.sheet(w, "S", "되돌리기 원단", 900, flute="BD")
    steps: list[b.Step] = [("OP05", None, None), ("OP06", None, None), ("OP07", None, None)]
    box = b.product(
        w, "되돌리기 상자", steps=steps, sheet_item=bd, print_method="none", blank=(700, 1000)
    )
    b.confirm(w, box)
    lay = b.layout(w, [(box, 1)], sheet_item=bd)
    o = b.order(w, [(box, 1000, 900)], layout_of={box.id: lay}, confirm_now=False)
    sales.confirm_order(db, o)
    (ln,) = o.lines
    assert o.status == "confirmed" and ln.due_confirmed_at is not None
    opt = _option(db, "sales_order", o, "order.unconfirm")
    assert opt.blockers == [] and any("납기 확정" in e for e in opt.effects)
    _run(db, "sales_order", o, "order.unconfirm", asker)
    assert o.status == "draft" and o.confirmed_at is None and ln.status == "registered"
    assert ln.due_confirmed_at is None and ln.first_due_date is None
    sales.confirm_order(db, o)  # 다시 앞으로
    assert o.status == "confirmed"
    # 생산 확정까지 가면 막는다
    released = b.order(w, [(box, 500, 900)], layout_of={box.id: lay})
    blockers = _option(db, "sales_order", released, "order.unconfirm").blockers
    assert any("생산 확정" in x for x in blockers) and any("Job" in x for x in blockers)


# ================================================================ 소부


@pytest.fixture
def m3(db: Session) -> Session:
    assert seed_demo(db)
    assert seed_sales_demo(db)
    assert seed_production_demo(db)
    return db


def test_plate_undone_and_unstart(m3: Session, asker: AppUser) -> None:
    job = m3.scalar(select(Job))
    assert job is not None
    wo = mat.plate_wo(job)
    assert wo is not None and wo.status == "waiting"
    wo.status, wo.started_at = "working", clock.now()
    if planning.needs_film(wo):
        planning.film_done(m3, wo)
    planning.set_plate_status(m3, wo, "done")
    _run(m3, "work_order", wo, "plate.undone", asker)
    assert wo.status == "working" and wo.done_at is None
    _run(m3, "work_order", wo, "plate.unstart", asker)
    assert wo.status == "waiting" and wo.started_at is None
    # 진행 기록은 Job에 남는다
    assert m3.scalar(
        select(ActivityLog.id).where(
            ActivityLog.entity == "job", ActivityLog.content.like("관리자 처리: 소부 시작 취소%")
        )
    )
    # 인쇄 실적이 있으면 막는다
    wo.status = "working"
    printing = planning.wo_of(job, planning.PRINT)
    assert printing is not None
    m3.add(WorkResult(work_order_id=printing.id, input_qty=D(10), good_qty=D(10)))
    m3.flush()
    assert "실적" in _option(m3, "work_order", wo, "plate.unstart").blockers[0]
    other = next(w for w in job.work_orders if w.process_code != planning.PLATE)
    assert revert.options(m3, _doc(m3, "work_order", other)) == []  # 소부만


# ================================================================ 정산서


def test_settlement_unconfirm(db: Session, asker: AppUser) -> None:
    assert seed_demo(db) and seed_sales_demo(db)
    assert seed_production_demo(db) and seed_planning_demo(db)
    job = db.scalar(select(Job))
    assert job is not None
    finish_job(db, job)
    month = period.month_of(clock.today())
    s = costing.build_settlements(db, month)[0]
    costing.confirm_settlement(db, s)
    _run(db, "settlement", s, "settlement.unconfirm", asker)
    assert s.status == "draft" and s.confirmed_at is None
    assert db.scalar(select(Notification).where(Notification.recipient_partner_id == s.partner_id))
    costing.confirm_settlement(db, s)  # 다시 앞으로
    costing.month_close(db, month).lock_at = clock.now()
    db.flush()
    assert "잠금" in _option(db, "settlement", s, "settlement.unconfirm").blockers[0]


# ================================================================ 화면


def test_revert_screen(
    client: TestClient,  # noqa: F811
    demo: Session,
    asker: AppUser,
    make_user: Callable[..., AppUser],
) -> None:
    lay = demo.scalar(select(Layout).where(Layout.status == "confirmed"))
    assert lay is not None
    md.stop_layout(demo, lay)
    demo.flush()
    page = ok(client, f"/admin/docs/layout-{lay.id}")
    assert "할 수 있는 처리" in page and "중지 취소" in page and "요청한 사람" in page
    url = f"/admin/docs/layout-{lay.id}/revert/layout.unstop"
    r = client.post(url, data={"reason": "", "requester": str(asker.id)})
    assert r.status_code == 422
    r = client.post(
        url, data={"reason": "목형실 요청", "requester": str(asker.id)}, follow_redirects=False
    )
    assert r.status_code == 303 and "reverted" in r.headers["location"]
    demo.refresh(lay)
    assert lay.status == "confirmed"
    page = ok(client, f"/admin/docs/layout-{lay.id}")
    assert "관리자 처리 (되돌리기)" in page
    assert "(관리자 처리)</td>" in page  # 시스템 관리자가 한 일은 누가 칸에 표시 (3장 11번)
    # 다른 부서는 못 한다
    c = login_as(("sales_lead",), make_user)
    assert c.post(url, data={"reason": "x", "requester": "1"}).status_code == 403
