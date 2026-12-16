"""M4 화면: 인쇄 계획 보드(드래그 편성 요청)·소부 작업 목록·작업지시·작업지시서 출력."""

import json
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock
from app.domain.masterdata.models import Equipment
from app.domain.production import planning
from app.domain.production.demo import seed_production_demo
from app.domain.production.models import Job, PrintPlan
from app.domain.production.plan_demo import seed_planning_demo
from app.domain.sales.demo import seed_sales_demo
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db

BOARD = {"HX-Request": "true", "HX-Target": "board"}


def toast(r: Any) -> dict[str, str]:
    return json.loads(r.headers["HX-Trigger"])["toast"]


@pytest.fixture
def m4(client: TestClient, db: Session) -> TestClient:  # noqa: F811
    assert seed_sales_demo(db)
    assert seed_production_demo(db)
    assert seed_planning_demo(db)
    return client


def _job(db: Session) -> Job:
    job = db.scalar(select(Job))
    assert job is not None
    return job


def test_m4_screens_open(m4: TestClient, db: Session) -> None:
    job = _job(db)
    board = ok(m4, "/production/plan")
    assert "P01" in board and job.code in board and "data-plan-cell" in board
    assert "08:30" in board  # 순번 1 예정 시작
    plates = ok(m4, "/production/plates")
    assert f"{job.code}-010" in plates and "06:30" in plates  # 필요 시각 = 08:30 − 2시간
    assert "자재 지연" in plates  # 회신 대기 자재
    wos = ok(m4, "/production/work-orders")
    assert f"{job.code}-020" in wos and "착수 가능" in wos
    detail = ok(m4, f"/production/jobs/{job.id}")
    assert "작업지시서 출력" in detail
    printed = ok(m4, f"/production/jobs/{job.id}/print")
    assert "작업지시서" in printed and f"{job.code}-080" in printed
    assert 'href="/design/output"' in ok(m4, "/production/plates")  # 디자인 › 출력 (12/16)


def test_drag_place_move_unplace(m4: TestClient, db: Session) -> None:
    job = _job(db)
    wo = planning.wo_of(job, "OP01")
    p02 = db.scalar(select(Equipment).where(Equipment.code == "P02"))
    assert wo and p02
    day = clock.today() + timedelta(days=2)
    r = m4.post(
        "/production/plan/place",
        data={"wo_id": wo.id, "equipment_id": p02.id, "plan_date": day.isoformat(), "index": 0},
        headers=BOARD,
    )
    assert r.status_code == 200 and "<html" not in r.text and "편성했어요" in toast(r)["message"]
    plan = db.scalar(select(PrintPlan))
    assert plan and plan.equipment_id == p02.id and plan.plan_date == day
    assert plan.status == "planned"  # 확정 범위(오늘·내일) 밖으로 옮기면 다시 계획
    r = m4.post("/production/plan/place", data={"wo_id": wo.id, "pool": "1"}, headers=BOARD)
    assert r.status_code == 200 and db.scalar(select(PrintPlan)) is None


def test_blocked_drag_shows_error_toast(m4: TestClient, db: Session) -> None:
    job = _job(db)
    wo = planning.wo_of(job, "OP01")
    assert wo is not None
    job.status, job.hold_reason = "hold", "디자인 변경"
    p01 = db.scalar(select(Equipment).where(Equipment.code == "P01"))
    assert p01
    r = m4.post(
        "/production/plan/place",
        data={"wo_id": wo.id, "equipment_id": p01.id, "plan_date": clock.today().isoformat()},
        headers=BOARD,
    )
    t = toast(r)
    assert r.status_code == 200 and t["tone"] == "error" and "보류" in t["message"]


def test_plate_tablet_flow(m4: TestClient, db: Session) -> None:
    job = _job(db)
    plate = planning.wo_of(job, "OP00")
    assert plate is not None
    for status in ("working", "done"):
        r = m4.post(
            f"/production/plates/{plate.id}", data={"status": status}, follow_redirects=False
        )
        assert r.status_code == 303
    assert plate.status == "done"
    r = m4.post(
        f"/production/plates/{plate.id}",
        data={"status": "remake", "note": "판 긁힘"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and plate.urgent
    assert "긴급 재소부" in ok(m4, "/production/plates")
