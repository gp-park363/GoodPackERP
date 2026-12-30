"""고객 발주·생산 확정 흐름 (변경 검토 3.1~3.3): 1차 확정 → 납기 최종 확정 → 생산 확정 스케줄잡.

데모: 등록 상태 고객 발주 (박스 + 같은 판 속지). 박스 디자인은 컨펌, 속지 디자인은 시안 발송 상태.
디자인 관문(소부·편성 확정은 컨펌 뒤, v1.4 3.9)은 생산 확정 뒤 디자인이 바뀐 경우에 남는다.
"""

import json
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core import clock, setting
from app.core.auth.service import create_user
from app.core.errors import BusinessError
from app.core.notify import Notification
from app.domain.masterdata import service as md
from app.domain.masterdata.demo import confirm_specs, seed_demo
from app.domain.masterdata.models import Equipment, Item
from app.domain.material import preorder
from app.domain.production import planning
from app.domain.production import service as prod
from app.domain.production.models import Job
from app.domain.sales import design_dept, release
from app.domain.sales import service as sales
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Design, SalesOrder, SalesOrderLine
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db

BOX, INSERT = "F001050002300", "I001050005100"


def ready_specs(db: Session) -> None:
    """데모 세트 박스를 생산 확정할 수 있게: 박스 인쇄 사양·칼사이즈, 속지 칼사이즈 확정 (12/18).
    속지 인쇄 사양은 디자인 확정(_confirm_insert) 때."""
    box = db.scalar(select(Item).where(Item.code == BOX))
    insert = db.scalar(select(Item).where(Item.code == INSERT))
    assert box and insert
    confirm_specs(db, [box])
    md.confirm_blank(db, insert)


@pytest.fixture
def demo(db: Session) -> Session:
    assert seed_demo(db)
    assert seed_sales_demo(db)
    ready_specs(db)
    return db


def _order(db: Session) -> SalesOrder:
    o = db.scalar(select(SalesOrder))
    assert o is not None and o.status == "draft"
    return o


def _line(o: SalesOrder, code: str) -> SalesOrderLine:
    return next(ln for ln in o.lines if ln.item.code == code)


def _design(db: Session, code: str) -> Design:
    d = db.scalar(select(Design).where(Design.code == code))
    assert d is not None
    return d


def _confirm_insert(db: Session) -> None:
    """속지 시안 컨펌 → 디자인실 디자인 확정 (인쇄 사양 확정, 12/18)."""
    d = _design(db, f"{INSERT}-D01-00")
    sales.reply_proof(db, d, "confirmed", replied_by="김담당")
    sales.fix_design(db, d)


def _jobs(db: Session, o: SalesOrder) -> list[Job]:
    return list(db.scalars(select(Job).where(Job.order_id == o.id)).unique())


def _released(db: Session) -> tuple[SalesOrder, Job]:
    o = _order(db)
    _confirm_insert(db)
    release.confirm_and_release(db, o)
    (job,) = _jobs(db, o)
    return o, job


def _printer(db: Session) -> Equipment:
    eq = Equipment(
        kind="PR",
        code="PR000009",
        name="1호기",
        process_code="OP01",
        max_sheet_length=800,
        max_sheet_width=1100,
        max_colors=4,
        sheets_per_hour=6000,
    )
    db.add(eq)
    db.flush()
    return eq


def test_first_confirm_makes_no_job(demo: Session) -> None:
    """1차 확정은 디자인 미확정이어도 된다. Job은 생기지 않고 태그로 기다릴 것을 보여 준다."""
    o = _order(demo)
    assert sales.confirm_order(demo, o) == []  # 속지 디자인 대기라 납기까지 확정하지 않는다
    assert o.status == "confirmed" and _jobs(demo, o) == []
    box, ins = _line(o, BOX), _line(o, INSERT)
    assert sales.line_tags(o, box) == ["due"]
    assert sales.line_tags(o, ins) == ["due", "design"]  # 구성품은 상위 라인의 납기를 따른다
    assert {"due", "design"} <= set(sales.order_flags(demo, o))
    with pytest.raises(BusinessError, match="디자인 확정 전"):
        sales.confirm_due(demo, o, box)  # 함께 앉는 속지 디자인이 아직
    with pytest.raises(BusinessError, match="상위 품목과 함께"):
        sales.confirm_due(demo, o, ins)
    assert preorder.open_for_preorder(o)  # 1차 확정 뒤에도 생산 확정 전이면 선발주
    with pytest.raises(BusinessError, match="등록 상태"):
        sales.confirm_order(demo, o)


def test_due_confirm_then_release(demo: Session) -> None:
    o = _order(demo)
    sales.confirm_order(demo, o)
    box = _line(o, BOX)
    _confirm_insert(demo)  # 디자인·목형이 다 됐다 → 담당 영업에 "납기 최종 확정 필요"
    assert box.due_ready_notified_at is not None
    r = release.run(demo)
    assert (r.released, r.failed, r.waiting) == (0, 0, 1)
    assert r.results[0]["reasons"] == [f"{BOX} 납기 미확정", f"{INSERT} 납기 미확정"]

    sales.confirm_due(demo, o, box)
    assert sales.line_tags(o, box) == [] and _line(o, INSERT).due_confirmed_at is not None
    r = release.run(demo)
    assert r.released == 1 and r.results[0]["lines"] == [BOX, INSERT]
    (job,) = _jobs(demo, o)
    assert box.released_at is not None and box.release_run_id == r.id
    assert box.status == "preparing" and sales.line_tags(o, box) == ["released"]
    assert not preorder.open_for_preorder(o)
    assert release.run(demo).results == []  # 다시 돌려도 그대로
    assert release.order_results(demo, o.id)[0][1]["state"] == "released"
    assert job.order_id == o.id


def test_reorder_confirms_due_at_first_confirm(demo: Session) -> None:
    """디자인·목형이 이미 확정돼 있으면(재주문) 1차 확정 때 납기까지 확정한다."""
    _confirm_insert(demo)
    o = _order(demo)
    assert [ln.item.code for ln in sales.confirm_order(demo, o)] == [BOX]
    assert sales.line_tags(o, _line(o, BOX)) == []


def test_failed_release_notifies_once(demo: Session) -> None:
    rep = create_user(demo, "rel-sales", "영업", "test-password-1", roles=("sales",))
    _confirm_insert(demo)
    o = _order(demo)
    sales.confirm_order(demo, o)
    o.confirmed_by = rep.id
    item = _line(o, BOX).item  # 검증 미통과 (빈 필수 칸)
    item.is_incomplete, item.missing_fields = True, "결속단위"
    r = release.run(demo)
    assert r.failed == 1 and "빈 필수 칸" in r.results[0]["reasons"][0]
    release.run(demo)  # 같은 이유는 다시 알리지 않는다 (6장 Q8)
    notes = demo.scalars(
        select(Notification).where(
            Notification.kind == "order.release_failed", Notification.recipient_user_id == rep.id
        )
    ).all()
    assert len({n.title for n in notes}) == 1 and len(notes) <= 2  # ERP + 바로채널 한 번
    assert _jobs(demo, o) == []


def test_design_change_resets_due(demo: Session) -> None:
    _confirm_insert(demo)
    o = _order(demo)
    sales.confirm_order(demo, o)
    box = _line(o, BOX)
    assert box.due_confirmed_at is not None
    new = sales.new_design_version(demo, _design(demo, f"{BOX}-D01-00"), "문구 수정")
    assert box.design_id == new.id and box.due_confirmed_at is None
    assert sales.line_tags(o, box) == ["due", "design"]
    # 생산 확정 전 라인은 판 구성·디자인·납기를 고칠 수 있다
    sales.update_order_line(demo, o, box, {"due_date": clock.today() + timedelta(days=30)})


def test_scheduled_slots(demo: Session) -> None:
    tz = clock.local_tz()
    monday = datetime(2026, 12, 14, 10, 59, tzinfo=tz)
    assert release.due_slot(demo, monday) is None
    assert release.due_slot(demo, monday.replace(hour=11, minute=5)) == "2026-12-14 11:00"
    assert release.due_slot(demo, monday.replace(hour=16)) == "2026-12-14 15:00"
    saturday = monday.replace(day=19, hour=12)
    assert release.due_slot(demo, saturday) is None
    setting.set_value(demo, setting.RELEASE_ON_HOLIDAY, True)
    setting.set_value(demo, setting.RELEASE_TIMES, "09:30, 잘못, 13:00")
    assert release.due_slot(demo, saturday) == "2026-12-19 09:30"

    r = release.run_scheduled(demo, monday.replace(hour=13, minute=1))
    assert r is not None and r.kind == "schedule" and r.slot == "2026-12-14 13:00"
    assert release.run_scheduled(demo, monday.replace(hour=13, minute=6)) is None


def test_design_gates_after_release_change(demo: Session) -> None:
    """생산 확정 뒤 디자인 새 버전: Job 디자인 교체, 소부·편성 확정은 다시 컨펌 뒤."""
    _, job = _released(demo)
    sales.new_design_version(demo, _design(demo, f"{INSERT}-D01-00"), "문구 수정")
    assert planning.design_pending(job) == [INSERT]
    plate = planning.wo_of(job, planning.PLATE)
    printing = planning.wo_of(job, planning.PRINT)
    assert plate is not None and printing is not None
    assert any("디자인 컨펌 대기" in u for u in planning.start_conditions(demo, plate))
    warn = planning.set_plan(demo, printing, (clock.today(), "night"), _printer(demo).id)
    assert any("작성만" in w for w in warn)  # 작성은 되고 확정은 컨펌 뒤
    n, skipped = planning.confirm(demo)
    assert n == 0 and any("디자인 컨펌 대기" in s for s in skipped)

    new = _design(demo, f"{INSERT}-D01-01")
    sales.send_proof(demo, new)
    sales.reply_proof(demo, new, "confirmed", replied_by="김담당")
    assert planning.design_gate(job) is None
    assert not any("디자인" in u for u in planning.start_conditions(demo, plate))


def test_design_due_alert_after_release_change(demo: Session) -> None:
    """컨펌 기한 = 인쇄 시작 − 소부 리드타임 − 출력 리드타임 (조건부 확정 기한은 없앰)."""
    planner = create_user(demo, "plan-t", "생산관리", "test-password-1", roles=("planning",))
    o, job = _released(demo)
    sales.new_design_version(demo, _design(demo, f"{INSERT}-D01-00"), "문구 수정")
    (row,) = planning.design_due_list(demo)
    assert row.job is job and row.deadline is None
    printing = planning.wo_of(job, planning.PRINT)
    assert printing is not None
    day = clock.today() + timedelta(days=2)
    planning.set_plan(
        demo, printing, (day, "day"), _printer(demo).id, today=day - timedelta(days=1)
    )
    (row,) = planning.design_due_list(demo)
    assert row.plan_due == day - timedelta(days=1) and row.deadline == row.plan_due
    assert planning.design_late(demo) == [] and planning.notify_design_due(demo) == 0
    assert "design_late" in prod.job_flags(demo, o, day)
    assert planning.notify_design_due(demo, day) == 1
    notes = demo.scalars(select(Notification).where(Notification.kind == "order.design_due"))
    assert [n for n in notes if n.recipient_user_id == planner.id]


def test_web_release_flow(client: TestClient, db: Session) -> None:  # noqa: F811
    assert seed_sales_demo(db)
    ready_specs(db)
    o = _order(db)
    assert "1차 확정</button>" in ok(client, f"/sales/orders/{o.id}")
    r = client.post(f"/sales/orders/{o.id}/confirm", follow_redirects=False)
    assert r.status_code == 303 and o.status == "confirmed"
    page = ok(client, f"/sales/orders/{o.id}")
    assert "납기 미확정" in page and "디자인 미확정" in page and "지금 생산 확정" in page
    assert "생산 확정 검증" in ok(client, f"/sales/orders/{o.id}?tab=check")

    _confirm_insert(db)
    box = _line(o, BOX)
    r = client.post(f"/sales/orders/{o.id}/lines/{box.id}/due-confirm")
    assert r.status_code == 200 and box.due_confirmed_at is not None
    r = client.post(f"/sales/orders/{o.id}/release")
    assert r.status_code == 200 and box.released_at is not None
    assert "생산 확정 1건" in json.loads(r.headers["HX-Trigger"])["toast"]["message"]
    assert o.code in ok(client, "/sales/release")
    r = client.post("/sales/release/run", follow_redirects=False)
    assert r.status_code == 303


def test_item_spec_confirms_gate_release(demo: Session) -> None:
    """판 구성이 확정돼도 품목 칼사이즈(목형실)·인쇄 사양(디자인실) 확정 전이면 생산 확정 안 함
    (12/18: 무지 소스 단상자가 목형·디자인 확정 전인데 내려간 일)."""
    o = _order(demo)
    _confirm_insert(demo)
    box = _line(o, BOX)
    box.item.blank_confirmed_at = None
    box.item.print_confirmed_at = None
    demo.flush()
    sales.confirm_order(demo, o)
    assert box.due_confirmed_at is None  # 기다릴 것이 있어 납기도 확정 안 됨
    assert sales.line_tags(o, box) == ["due", "design", "die"]
    with pytest.raises(BusinessError):
        sales.confirm_due(demo, o, box)
    r = release.run(demo, order=o)
    assert r.released == 0 and box.released_at is None
    reasons = r.results[0]["reasons"]
    assert f"{BOX} 디자인 미확정 (인쇄 사양 확정 전)" in reasons
    assert f"{BOX} 목형 미확정 (칼사이즈 확정 전)" in reasons
    # 목형실·디자인실이 확정하면 납기 확정 → 생산 확정
    md.confirm_blank(demo, box.item)
    md.confirm_print(demo, box.item, md.print_values(box.item))
    sales.confirm_due(demo, o, box)
    assert release.run(demo, order=o).released == 1 and box.released_at is not None


def test_plain_item_with_finishing_needs_design(demo: Session) -> None:
    """무지라도 후가공(박·형압 등)이 있으면 디자인 확정이 필요하다. 코팅만은 필요 없다 (12/18)."""
    o = _order(demo)
    _confirm_insert(demo)
    box = _line(o, BOX)
    it = box.item
    it.print_method, it.front_colors, it.back_colors = "none", None, None
    it.coating, it.finishes = None, "PRESS"  # 무지 + 형압
    it.print_confirmed_at = None
    demo.flush()
    assert sales.needs_design(it)
    sales.confirm_order(demo, o)
    assert "design" in sales.line_tags(o, box)
    assert "/design/print/" in "".join(  # 디자인실 인쇄 사양 확정 목록에 나온다
        f"/design/print/{r.item.id}" for r in design_dept.print_queue(demo) if r.item.id == it.id
    )
    it.coating, it.finishes = "MATTE", None  # 코팅만 있으면 디자인 확정 없이
    demo.flush()
    assert not sales.needs_design(it) and "design" not in sales.line_tags(o, box)
