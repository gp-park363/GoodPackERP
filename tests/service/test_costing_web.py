"""M6 화면: 출하 대기 → 지시 → 적재 → 확정·거래명세서·라벨, 재고, Job 원가, 정산, 월 마감, 손익."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock
from app.domain.costing import period
from app.domain.costing.demo import finish_job
from app.domain.production.demo import seed_production_demo
from app.domain.production.models import Job
from app.domain.production.plan_demo import seed_planning_demo
from app.domain.sales.demo import seed_sales_demo
from app.domain.shipping.models import Shipment
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처
from tests.service.test_planning_web import toast

pytestmark = pytest.mark.db


@pytest.fixture
def m6(client: TestClient, db: Session) -> TestClient:  # noqa: F811
    assert seed_sales_demo(db)
    assert seed_production_demo(db)
    assert seed_planning_demo(db)
    job = db.scalar(select(Job))
    assert job is not None
    finish_job(db, job)
    return client


def test_ship_flow_screens(m6: TestClient, db: Session) -> None:
    job = db.scalar(select(Job))
    assert job is not None
    order = job.order
    line = next(ln for ln in order.lines if ln.demand_kind == "order")
    page = ok(m6, "/shipping")
    assert order.code in page and f'name="qty-{line.id}"' in page
    r = m6.post(
        "/shipping/shipments",
        data={"order_id": order.id, f"qty-{line.id}": "1000", "vehicle": "5톤"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    sh = db.scalar(select(Shipment))
    assert sh is not None and sh.status == "draft"
    assert sh.code in ok(m6, "/shipping/shipments")
    detail = ok(m6, f"/shipping/shipments/{sh.id}")
    assert "적재 스캔" in detail and "0 / 1" in detail
    lot = sh.lines[0].picks[0].lot
    assert lot.lot_no in ok(m6, f"/shipping/lots/{lot.id}/label")
    r = m6.post(
        f"/shipping/shipments/{sh.id}/load", data={"lot_no": lot.lot_no}, follow_redirects=False
    )
    assert r.status_code == 303
    r = m6.post(f"/shipping/shipments/{sh.id}/confirm", follow_redirects=False)
    assert r.status_code == 303 and sh.status == "confirmed"
    inv = ok(m6, f"/shipping/shipments/{sh.id}/invoice")
    assert "거래명세서" in inv and order.customer.name in inv and "세액" in inv
    assert "사내 재고" in ok(m6, "/inventory")
    month = period.month_of(clock.today())
    pnl = ok(m6, f"/costing/pnl?month={month}&by=customer")
    assert order.customer.name in pnl
    assert 'href="/costing/pnl"' in pnl  # 메뉴 열림 (M6)


def test_costing_screens(m6: TestClient, db: Session) -> None:
    job = db.scalar(select(Job))
    assert job is not None
    assert job.code in ok(m6, "/costing/jobs")
    page = ok(m6, f"/costing/jobs/{job.id}")
    assert "공동원가" in page and "견적 대비 실제" in page and "최소 정산" in page
    month = period.month_of(clock.today())
    r = m6.post("/costing/settlements/build", data={"month": month}, follow_redirects=False)
    assert r.status_code == 303
    st = ok(m6, f"/costing/settlements?month={month}")
    assert "A코팅" in st and "최소 정산 적용" in st
    close = ok(m6, f"/costing/close?month={month}")
    assert "매출 확정" in close and "잠금" in close
    r = m6.post(f"/costing/close/{month}/sales", follow_redirects=False)
    assert r.status_code == 303
    r = m6.post(f"/costing/close/{month}/settle", headers={"HX-Request": "true"})
    assert r.status_code == 422 and "정산서" in toast(r)["message"]  # 정산서 확정 전
