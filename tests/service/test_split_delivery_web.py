"""분할 납품 화면 (12/18): 영업 라인 표시·납품 요청 → 생산관리 인쇄 진행·Lot 만들기."""

import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core import clock
from app.domain.production import lots
from app.domain.production.models import ChangeRequest, Job
from app.domain.sales import release
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import DeliveryCall
from tests.service.test_masterdata_web import client, ok  # noqa: F401
from tests.service.test_release import BOX, _confirm_insert, _line, _order, ready_specs

pytestmark = pytest.mark.db


def _toast(r) -> str:
    return json.loads(r.headers.get("HX-Trigger", "{}")).get("toast", {}).get("message", "")


def test_split_delivery_screens(client: TestClient, db: Session) -> None:  # noqa: F811
    assert seed_sales_demo(db)
    ready_specs(db)
    o = _order(db)
    box = _line(o, BOX)
    page = ok(client, f"/sales/orders/{o.id}")
    assert 'name="split_delivery"' in page
    r = client.post(
        f"/sales/orders/{o.id}/lines/{box.id}",
        data={"qty": str(box.qty), "split_delivery": "on"},
    )
    assert r.status_code == 200 and box.split_delivery
    assert all(c.split_delivery for c in o.lines if c.parent_line_id == box.id)
    _confirm_insert(db)
    release.confirm_and_release(db, o)
    job = db.scalar(select(Job).where(Job.order_id == o.id))
    assert job is not None and job.status == "review" and not job.work_orders

    # 영업 납품 요청
    due = clock.today() + timedelta(days=7)
    r = client.post(
        f"/sales/orders/{o.id}/lines/{box.id}/delivery-calls",
        data={"qty": "500", "due_date": due.isoformat(), "note": "1차"},
    )
    assert r.status_code == 200 and "생산관리에 보냈어요" in _toast(r)
    assert "분할 납품" in r.text and "생산 확인 대기" in r.text
    call = db.scalar(select(DeliveryCall))
    assert call is not None

    # 생산관리: 인쇄 진행 → Lot 만들기
    page = ok(client, f"/production/jobs/{job.id}")
    assert "/split/start" in page and "분할 확인 대기" in page
    r = client.post(f"/production/jobs/{job.id}/split/start", follow_redirects=False)
    assert r.status_code == 303 and job.status == "preparing"
    assert {w.process_code for w in job.work_orders} <= {"OP00", "OP01"}
    page = ok(client, f"/production/jobs/{job.id}")
    assert "Lot 만들기" in page and f'value="{call.id}"' in page
    sheets = lots.sheets_for(job, box.id, call.qty)
    r = client.post(
        f"/production/jobs/{job.id}/split/lots",
        data={"call_id": str(call.id), "sheets": str(sheets)},
        follow_redirects=False,
    )
    assert r.status_code == 303 and call.status == "planned"
    lot = db.get(Job, call.job_id)
    assert lot is not None and lot.code == f"{job.code}-L1"
    assert "모 Job" in ok(client, f"/production/jobs/{lot.id}")
    assert lot.code in ok(client, f"/production/jobs/{job.id}")
    assert lot.code in ok(client, f"/sales/orders/{o.id}")

    # 원가: 모 Job은 Lot 합계, Lot은 인쇄 배부 안내
    page = ok(client, f"/costing/jobs/{job.id}")
    assert "분할 납품 최종 원가" in page and lot.code in page
    assert "분할 납품 Lot" in ok(client, f"/costing/jobs/{lot.id}")


def test_split_close_screen(client: TestClient, db: Session) -> None:  # noqa: F811
    """[모 Job 종료]: 인쇄가 끝나고 Lot이 있을 때만, 남은 시트는 손실."""
    assert seed_sales_demo(db)
    ready_specs(db)
    o = _order(db)
    box = _line(o, BOX)
    client.post(
        f"/sales/orders/{o.id}/lines/{box.id}",
        data={"qty": str(box.qty), "split_delivery": "on"},
    )
    _confirm_insert(db)
    release.confirm_and_release(db, o)
    job = db.scalar(select(Job).where(Job.order_id == o.id))
    assert job is not None
    lots.start_print(db, job)
    lots.create_lot(db, job, 10)
    assert "/split/close" not in ok(client, f"/production/jobs/{job.id}")  # 인쇄 전
    for w in job.work_orders:
        w.status = "done"
    db.flush()
    page = ok(client, f"/production/jobs/{job.id}")
    assert "/split/close" in page and "인쇄 양품" in page
    r = client.post(f"/production/jobs/{job.id}/split/close", follow_redirects=False)
    assert r.status_code == 303 and job.status == "closed"
    assert "모 Job은 종료됐어요" in ok(client, f"/production/jobs/{job.id}")


def test_supplement_screen(client: TestClient, db: Session) -> None:  # noqa: F811
    """부족분 추가 생산: 원 Job 화면에서 요청 → 생산리더 승인(변경 승인) → 보충 Job."""
    assert seed_sales_demo(db)
    ready_specs(db)
    o = _order(db)
    box = _line(o, BOX)
    _confirm_insert(db)
    release.confirm_and_release(db, o)
    job = db.scalar(select(Job).where(Job.order_id == o.id))
    assert job is not None
    page = ok(client, f"/production/jobs/{job.id}")
    assert "부족분 추가 생산" in page and "/supplement" in page
    r = client.post(
        f"/production/jobs/{job.id}/supplement",
        data={"line_id": str(box.id), "qty": "300", "reason": "인쇄 불량"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert db.scalar(select(Job).where(Job.supplement_of_id == job.id)) is None  # 승인 전
    assert "생산리더 승인 대기" in ok(client, f"/production/jobs/{job.id}")
    cr = db.scalar(select(ChangeRequest).where(ChangeRequest.kind == "supplement"))
    assert cr is not None and cr.status == "pending"
    assert "부족분 추가 생산" in ok(client, "/board?view=all&category=change")
    r = client.post(f"/production/changes/{cr.id}/approve", data={"note": ""})
    assert r.status_code in (200, 303) and cr.status == "approved"
    sup = db.scalar(select(Job).where(Job.supplement_of_id == job.id))
    assert sup is not None and sup.code == f"{job.code}-R1"
    assert "보충) Job이에요" in ok(client, f"/production/jobs/{sup.id}")
    assert sup.code in ok(client, f"/production/jobs/{job.id}")
    assert "부족 마감" not in ok(client, f"/sales/orders/{o.id}?tab=lines")  # 출하 전
