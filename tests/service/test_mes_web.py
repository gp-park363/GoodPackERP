"""M5 화면: 태블릿 실적·Split·재공·사내 반입·외주 발주, 외주사 포털 (회신 → 수령 → 실적 → 출고)."""

import json
from collections.abc import Callable, Iterator
from decimal import Decimal as D
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock
from app.core.auth.models import AppUser
from app.core.db import get_db
from app.domain.material import service as mat
from app.domain.material.models import PurchaseOrder
from app.domain.mes import service as mes
from app.domain.mes.demo import seed_mes_demo
from app.domain.mes.models import LotMove, OutsourceOrder, WorkResult
from app.domain.production.demo import seed_production_demo
from app.domain.production.models import Job, WorkOrder
from app.domain.production.plan_demo import seed_planning_demo
from app.domain.sales.demo import seed_sales_demo
from app.web.portal.main import app as portal_app
from tests.service.test_auth import csrf_of, login
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db

ME = mes.Actor(user_id=None)


def toast(r: Any) -> dict[str, str]:
    return json.loads(r.headers["HX-Trigger"])["toast"]


@pytest.fixture
def m5(client: TestClient, db: Session) -> TestClient:  # noqa: F811
    assert seed_sales_demo(db)
    assert seed_production_demo(db)
    assert seed_planning_demo(db)
    assert seed_mes_demo(db)  # 첫 외주(코팅) 발주
    po = db.scalar(select(PurchaseOrder))
    assert po is not None
    for ln in po.lines:  # 원지·원단 입고
        mat.accept(db, po, ln, [(ln.qty, clock.today())], mat.Actor(user_id=None))
        mat.receive(db, ln.deliveries[0], ln.qty, None)
    return client


def _job(db: Session) -> Job:
    job = db.scalar(select(Job))
    assert job is not None
    return job


def _wo(job: Job, process: str) -> WorkOrder:
    return next(w for w in job.work_orders if w.process_code == process and not w.piece_lot_id)


def _print(db: Session, job: Job) -> None:
    mes.record_result(db, _wo(job, "OP00"), ME, input_qty=D(4), good_qty=D(4))
    mes.record_result(db, _wo(job, "OP01"), ME, input_qty=D(1011), good_qty=D(1011))


def test_m5_screens_open(m5: TestClient, db: Session) -> None:
    job = _job(db)
    coat = db.scalar(
        select(OutsourceOrder)
        .where(OutsourceOrder.status == "sent", OutsourceOrder.amount == 50000)
        .order_by(OutsourceOrder.id.desc())
    )
    assert coat is not None
    assert 'href="/mes/wip"' in ok(m5, "/mes")  # 메뉴 열림 (M5)
    assert coat.code in ok(m5, "/outsource/orders")
    detail = ok(m5, f"/outsource/orders/{coat.id}")
    assert "50,000" in detail and "회신 대리 입력" in detail  # 최소 정산 금액
    assert job.code in ok(m5, f"/mes/wo/{_wo(job, 'OP01').id}")
    ok(m5, "/mes/moves")
    ok(m5, "/mes/wip")
    assert "Split할 수 없어요" in ok(m5, f"/mes/split/{job.id}") or "예상 개체 수" in ok(
        m5, f"/mes/split/{job.id}"
    )
    # 바코드 스캔 = 번호 입력 → 작업지시 화면으로
    r = m5.get(f"/mes?code={_wo(job, 'OP01').code}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/mes/wo/{_wo(job, 'OP01').id}"


def test_tablet_result_and_flow_guard(m5: TestClient, db: Session) -> None:
    job = _job(db)
    plate = _wo(job, "OP00")
    r = m5.post(
        f"/mes/wo/{plate.id}",
        data={"input_qty": "4", "good_qty": "4", "defect_qty": "0"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and "msg=result" in r.headers["location"]
    assert plate.status == "done"
    printing = _wo(job, "OP01")
    assert f"/mes/wo/{printing.id}" in r.headers["location"]  # 다음 사내 공정으로
    r = m5.post(
        f"/mes/wo/{printing.id}",
        data={"input_qty": "1,011", "good_qty": "1000", "defect_qty": "11",
              "defect_reason": "print"},
        follow_redirects=False,
    )  # fmt: skip
    assert r.status_code == 303 and job.wip_qty == 1000
    # 순서를 건너뛰면 오류 토스트 (HTMX 요청)
    r = m5.post(
        f"/mes/wo/{_wo(job, 'OP05').id}",
        data={"input_qty": "1", "good_qty": "1"},
        headers={"HX-Request": "true"},
    )
    assert "앞 공정" in r.text or "앞 공정" in toast(r)["message"]
    assert (
        db.scalar(select(WorkResult).where(WorkResult.work_order_id == _wo(job, "OP05").id)) is None
    )


def test_split_preview_block(m5: TestClient, db: Session) -> None:
    job = _job(db)
    job.wip_qty = D(970)
    r = m5.get(
        f"/mes/split/{job.id}?done=100",
        headers={"HX-Request": "true", "HX-Target": "split-rows"},
    )
    assert r.status_code == 200 and "<html" not in r.text
    ups = sorted(ji.up for ji in job.items)
    assert all(f"{100 * u:,}" in r.text for u in ups)  # 예상 개체 수 = 완료 시트 × UP


@pytest.fixture
def portal(
    m5: TestClient, db: Session, make_user: Callable[..., AppUser]
) -> Iterator[tuple[TestClient, OutsourceOrder]]:
    """코팅 외주를 테스트 외주사(커밋된) 것으로 바꾸고, 그 소속 사용자로 포털에 로그인한다."""
    user = make_user(roles=("partner_reply", "partner_result", "partner_ship"), partner=True)
    os = db.scalar(select(OutsourceOrder).where(OutsourceOrder.status == "sent"))
    assert os is not None and user.partner_id
    os.partner_id = user.partner_id
    mes.os_wo(db, os).partner_id = user.partner_id
    db.flush()

    def override() -> Iterator[Session]:
        sp = db.begin_nested()
        try:
            yield db
            if sp.is_active:
                sp.commit()
        except Exception:
            if sp.is_active:
                sp.rollback()
            raise

    c = TestClient(portal_app)
    login(c, user)
    c.headers["X-CSRF-Token"] = csrf_of(c.get("/").text)
    portal_app.dependency_overrides[get_db] = override
    yield c, os
    portal_app.dependency_overrides.pop(get_db, None)


def test_portal_outsource_flow(
    m5: TestClient, portal: tuple[TestClient, OutsourceOrder], db: Session
) -> None:
    c, os = portal
    job = _job(db)
    assert "회신할 외주 발주" in ok(c, "/")
    page = ok(c, f"/os/{os.id}")
    assert "수락" in page and os.viewed_at is not None  # 열람 = 수신
    assert job.order.customer.name not in page  # 고객명 마스킹 (미결 12 기본값)
    day = clock.today().isoformat()
    r = c.post(
        f"/os/{os.id}/reply",
        data={"kind": "accept", "start_plan": day, "finish_plan": day},
        follow_redirects=False,
    )
    assert r.status_code == 303 and os.status == "accepted"
    _print(db, job)
    r = m5.post(f"/outsource/orders/{os.id}/ship", follow_redirects=False)  # 사급 출고
    assert r.status_code == 303
    move = db.scalar(select(LotMove).where(LotMove.status == "shipped"))
    assert move is not None and move.to_partner_id == os.partner_id
    assert "수령 확인할 재공" in ok(c, "/")
    r = c.post(
        f"/os/{os.id}/receive/{move.id}", data={"received_qty": "1011"}, follow_redirects=False
    )
    assert r.status_code == 303 and job.wip_partner_id == os.partner_id
    r = c.post(
        f"/os/{os.id}/result",
        data={"input_qty": "1011", "good_qty": "1000", "defect_qty": "11",
              "defect_reason": "coating"},
        follow_redirects=False,
    )  # fmt: skip
    assert r.status_code == 303 and os.status == "done"
    assert "출고할 외주" in ok(c, "/")
    r = c.post(f"/os/{os.id}/ship", data={"note": "1톤 트럭"}, follow_redirects=False)
    assert r.status_code == 303
    nxt = db.scalar(select(LotMove).where(LotMove.status == "shipped"))
    assert nxt is not None and nxt.from_partner_id == os.partner_id and nxt.qty == 1000
    assert nxt.to_kind == "partner"  # 실크 외주처로 직송


def test_portal_isolation(portal: tuple[TestClient, OutsourceOrder], db: Session) -> None:
    c, os = portal
    other = db.scalar(select(OutsourceOrder).where(OutsourceOrder.id != os.id))
    assert other is not None
    if other.status == "draft":  # 외주처 단가가 있으면 이미 자동 발송 (12/17)
        mes.send_os(db, other)
    assert c.get(f"/os/{other.id}").status_code == 404
    r = c.post(f"/os/{other.id}/reply", data={"kind": "reject", "reason": "x"})
    assert r.status_code == 404 and other.status == "sent"
