"""v1.4 4단계: 판 구성 디자인부 일원화, 목형 의뢰(판) → 목형 발주·잠금·Job 연결, 목형비 옵션.
12/24 의뢰 분리: 목형은 목형 의뢰(목형실 접수)의 판에서 발주한다."""

from datetime import timedelta
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401  모든 테이블 등록 (생산 훅 포함)
from app.core import clock
from app.core.auth.service import create_user
from app.core.errors import BusinessError
from app.core.notify import Notification
from app.domain.masterdata import dielines
from app.domain.masterdata import service as md
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Asset, Item, Layout, Partner
from app.domain.production import die
from app.domain.production.models import Job
from app.domain.sales import release
from app.domain.sales import request as rq
from app.domain.sales import service as sales
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Design, DesignRequest, SalesOrder
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db

BOX, INSERT = "F001050002300", "I001050005100"


@pytest.fixture
def demo(db: Session) -> Session:
    seed_demo(db)
    seed_sales_demo(db)
    return db


def _item(db: Session, code: str) -> Item:
    it = db.scalar(select(Item).where(Item.code == code))
    assert it is not None
    return it


def _partner(db: Session) -> Partner:
    p = db.scalar(select(Partner).where(Partner.kind.in_(("outsource", "both"))))
    assert p is not None
    return p


def _quote_plate(db: Session, name: str = "세트 박스") -> tuple[sales.Quote, Layout]:
    """박스 2조 + 속지 4조 견적 판."""
    box, insert = _item(db, BOX), _item(db, INSERT)
    q = sales.create_quote(db, {"customer_id": box.customer_id})
    a = sales.add_quote_line(db, q, box.id, tiers="1000")
    b = sales.add_quote_line(db, q, insert.id, tiers="1000")
    lay = sales.designate_quote_layout(db, q, [(a.id, 2, False), (b.id, 4, False)])
    lay.name = name
    return q, lay


def _accepted_request(db: Session, name: str = "세트 박스") -> DesignRequest:
    """견적 판 → 칼선 의뢰(견적에서) → 목형실 접수 (12/29: 판에서 의뢰하지 않음)."""
    q, _ = _quote_plate(db, name)
    req = rq.create_dieline_request(
        db,
        q,
        [ln.id for ln in q.lines],
        {"due_date": clock.today() + timedelta(days=20), "title": name},
    )
    rq.submit(db, req)
    rq.accept(db, req)
    return req


def _lay(db: Session, req: DesignRequest) -> Layout:
    (lay,) = rq.layouts_of(db, req)
    return lay


def test_layout_from_request_and_die_lock(demo: Session) -> None:
    req = _accepted_request(demo)
    lay = _lay(demo, req)
    assert req.kind == "die" and req.code.startswith("MR-")
    assert lay.status == "draft" and lay.dieline.set_id == req.items[0].dieline_set_id
    assert lay.layout_type == "mixed"  # 박스 + 속지 = 합판 (12/21)
    assert sorted((ln.item.code, ln.up) for ln in lay.lines) == [(BOX, 2), (INSERT, 4)]
    assert (lay.sheet_length, lay.sheet_width) == (788, 1091)  # 박스 재단 규격
    assert rq.layouts_of(demo, req) == [lay]

    with pytest.raises(BusinessError, match="확정한 칼선 안"):
        die.order_die(demo, lay, partner_id=_partner(demo).id)
    md.confirm_layout(demo, lay)
    md.update_layout_line(demo, lay, lay.lines[1], 4)  # 확정 뒤에도 목형 전이면 고친다
    with pytest.raises(BusinessError, match="목형 업체"):
        die.order_die(demo, lay, partner_id=None)
    task = die.order_die(demo, lay, partner_id=_partner(demo).id, cost=D(350000))
    assert task.status == "working" and task.request_id == req.id and task.job_id is None
    assert lay.locked_at is not None
    with pytest.raises(BusinessError, match="잠긴"):
        md.update_layout_line(demo, lay, lay.lines[0], 3)
    with pytest.raises(BusinessError, match="이미 목형 작업"):
        die.order_die(demo, lay, partner_id=_partner(demo).id)
    assert lay in md.locked_layouts_of(demo, _item(demo, BOX).id)

    asset = die.complete_die(demo, task)
    assert asset.kind == "MD" and asset.layout_id == lay.id and asset.cost == D(350000)
    assert task.status == "done" and task.asset_id == asset.id


def test_die_needs_accepted_die_request(demo: Session) -> None:
    lay = demo.scalar(select(Layout).where(Layout.code == "L00105001201"))
    assert lay is not None
    with pytest.raises(BusinessError, match="목형 의뢰가 있는 판배열"):
        die.order_die(demo, lay, partner_id=_partner(demo).id)
    q, qlay = _quote_plate(demo)
    req = rq.create_dieline_request(
        demo, q, [ln.id for ln in q.lines], {"due_date": clock.today() + timedelta(days=9)}
    )
    rq.submit(demo, req)
    md.confirm_layout(demo, qlay)
    with pytest.raises(BusinessError, match="목형 의뢰가 있는 판배열"):
        die.order_die(demo, qlay, partner_id=_partner(demo).id)  # 의뢰만 하고 접수 전
    # 재주문처럼 칼선 의뢰가 없는 판은 판배열의 [목형 의뢰]로 (12/29)
    for a in demo.scalars(select(Asset).where(Asset.kind == "MD", Asset.layout_id == lay.id)):
        a.status = "disposed"
    lay.dieline.die_id = None
    dielines.request_die(demo, lay.dieline)
    task = die.order_die(demo, lay, partner_id=_partner(demo).id)
    assert task.request_id is None and task.dieline_id == lay.dieline_id


def test_die_ordered_before_order_links_to_job(demo: Session) -> None:
    """고객 발주 확정 때 같은 판 구성의 목형 작업을 새로 만들지 않고 Job에 연결 (3.8)."""
    lay = demo.scalar(select(Layout).where(Layout.code == "L00105001201"))
    assert lay is not None
    for a in demo.scalars(select(Asset).where(Asset.kind == "MD", Asset.layout_id == lay.id)):
        a.status = "disposed"  # 기존 목형이 없다고 치고
    lay.dieline.die_id = None
    dielines.request_die(demo, lay.dieline)  # 판배열의 [목형 의뢰] (재주문, 12/29)
    task = die.order_die(demo, lay, partner_id=_partner(demo).id, cost=D(200000))

    o = demo.scalar(select(SalesOrder))
    assert o is not None
    d = demo.scalar(select(Design).join(Item).where(Item.code == INSERT))
    assert d is not None
    sales.reply_proof(demo, d, "confirmed", replied_by="김담당")
    release.confirm_and_release(demo, o)
    job = demo.scalar(select(Job).where(Job.layout_id == lay.id))
    assert job is not None
    pp03 = [t for t in job.prep_tasks if t.task_code == "PP03"]
    assert pp03 == [task] and task.job_id == job.id  # 새로 만들지 않고 연결

    from app.domain.production import service as prod

    prod.set_prep_status(demo, task, "done")  # Job 화면에서 완료해도 자산 등록
    assert task.asset_id is not None


def test_stopped_request_die_cost_decision(demo: Session) -> None:
    boss = create_user(demo, "boss-t", "팀장", "test-password-1", roles=("sales", "sales_lead"))
    req = _accepted_request(demo)
    lay = _lay(demo, req)
    md.confirm_layout(demo, lay)
    task = die.order_die(demo, lay, partner_id=_partner(demo).id, cost=D(300000))
    assert die.pending_cost_decisions(demo) == []
    with pytest.raises(BusinessError, match="중지된 의뢰"):
        die.decide_cost(demo, task, "company", None)

    rq.stop(demo, req, "실주")
    assert die.pending_cost_decisions(demo) == [task]
    note = demo.scalar(
        select(Notification).where(
            Notification.kind == "die.cost", Notification.recipient_user_id == boss.id
        )
    )
    assert note is not None and "회사 부담" in (note.body or "")  # 설정 기본값 안내

    with pytest.raises(BusinessError, match="중 하나"):
        die.decide_cost(demo, task, "nope", None)
    die.decide_cost(demo, task, "dispose", "고객 변심")
    assert task.cost_option == "dispose" and task.status == "skipped"
    assert lay.status == "stopped"
    assert die.pending_cost_decisions(demo) == []
    assert task in die.cost_decisions(demo, f"{clock.today():%Y-%m}")
    with pytest.raises(BusinessError):
        die.decide_cost(demo, task, "company", None)  # 두 번 결정하지 않는다


def test_charge_makes_customer_owned_die(demo: Session) -> None:
    req = _accepted_request(demo)
    lay = _lay(demo, req)
    md.confirm_layout(demo, lay)
    task = die.order_die(demo, lay, partner_id=_partner(demo).id, cost=D(100000))
    asset = die.complete_die(demo, task)
    rq.stop(demo, req)
    die.decide_cost(demo, task, None, None)  # 비우면 기본값 = 회사 부담
    assert task.cost_option == "company" and asset.status == "active"
    req2 = _accepted_request(demo)  # 중지했으니 같은 제품으로 다시 의뢰할 수 있다
    lay2 = _lay(demo, req2)
    md.confirm_layout(demo, lay2)
    t2 = die.order_die(demo, lay2, partner_id=_partner(demo).id, cost=D(100000))
    a2 = die.complete_die(demo, t2)
    rq.stop(demo, req2)
    die.decide_cost(demo, t2, "charge", "고객 청구서 발행")
    assert a2.owner == "customer"


# ================================================================ 화면


@pytest.fixture
def web(client: TestClient, db: Session) -> TestClient:  # noqa: F811
    seed_sales_demo(db)
    return client


def test_request_layout_die_screens(web: TestClient, db: Session) -> None:
    req = _accepted_request(db, "세트 판 구성")
    # 의뢰 화면에서는 판 구성을 만들지 않는다 (12/15: 견적·판 대장에서)
    page = ok(web, f"/sales/requests/{req.id}")
    assert "판 구성 만들기" not in page
    assert web.post(f"/sales/requests/{req.id}/layouts", data={}).status_code in (404, 405)
    lay = _lay(db, req)
    assert lay.name == "세트 판 구성" and len(lay.lines) == 2
    layout_page = ok(web, f"/masterdata/layouts/{lay.id}")
    assert req.code in layout_page and "생산 확인" not in layout_page
    # 칼선 작업 (12/29): 칼선 화면에서 칼사이즈를 넣고 칼선 확정 = 판 확정 + 의뢰 확정 (목형 없이)
    (ri,) = req.items
    ds, dl = ri.dieline_set, lay.dieline
    assert ds is not None and dl is not None and dl.set_id == ds.id
    assert f'href="/design/dielines/{ds.id}?ri={ri.id}"' in ok(web, f"/sales/requests/{req.id}")
    page = ok(web, f"/design/dielines/{ds.id}?ri={ri.id}")
    base = f"/design/dielines/{ds.id}"
    assert f'action="{base}/confirm"' in page
    assert f'action="{base}/dielines/{dl.id}/die"' in page  # 기존 목형 연결
    p = f"d{dl.id}_"
    r = web.post(
        base,
        data={"name": ds.name, p + "blank_length": "640", p + "blank_width": "480"},
        files={p + "file": ("plan.dxf", b"cad", "application/octet-stream")},
        follow_redirects=False,
    )  # fmt: skip
    assert r.status_code == 303 and lay.blank_length == D(640) and dl.file_id is not None
    r = web.post(f"{base}/confirm", follow_redirects=False)
    assert r.status_code == 303 and dl.status == "confirmed" and lay.status == "confirmed"
    assert req.status == "confirmed" and lay.locked_at is None
    # 목형 작업: 목형 의뢰 → 발주 (칼선 잠금)
    web.post(f"{base}/dielines/{dl.id}/die-request", follow_redirects=False)
    assert dl.die_requested_at is not None
    assert dl.code in ok(web, "/design/dies?tab=request")
    r = web.post(
        f"/design/dies/dielines/{dl.id}/order",
        data={"partner_id": _partner(db).code, "cost": "250000"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and dl.locked_at is not None and lay.locked_at is not None
    assert ri.die_need == "new"
    (task,) = die.die_tasks(db, request_id=req.id)
    assert task.code in ok(web, "/design/dies?tab=waiting")
    assert "잠금" in ok(web, f"/sales/requests/{req.id}")
    assert "목형을 발주해 판배열이 잠겼어요" in ok(web, f"/masterdata/layouts/{lay.id}")
    box = _item(db, BOX)
    assert "목형을 발주한 판 구성" in ok(web, f"/masterdata/items/{box.id}")

    assert "발주함" in ok(web, f"/masterdata/items/{box.id}?tab=design")
    r = web.post(f"/design/dies/{task.id}/done", follow_redirects=False)  # 입고 (생산관리)
    assert r.status_code == 303 and task.status == "done"
    assert task.code in ok(web, "/design/dies?tab=done")
    assert "목형 있음" in ok(web, f"/design/blanks/{box.id}")
    web.post(f"/sales/requests/{req.id}/stop", data={"reason": "실주"})
    assert "비용 처리를 정해 주세요" in ok(web, f"/sales/requests/{req.id}")
    r = web.post(
        f"/sales/requests/{req.id}/dies/{task.id}/cost",
        data={"option": "asset", "note": "다음 고객 발주 대비"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and task.cost_option == "asset"
    assert "판 구성 확정 대기" in ok(web, "/todo")
