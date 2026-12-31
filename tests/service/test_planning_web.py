"""M4 화면: 작업계획(공정별 목록)·기계 배정(공정 팀장)·출력 작업 목록·작업지시·작업지시서 출력."""

import json
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock
from app.core.auth.models import AppUser
from app.domain.masterdata.models import Equipment
from app.domain.production import planning
from app.domain.production.demo import seed_production_demo
from app.domain.production.models import Job, WorkPlan
from app.domain.production.plan_demo import seed_planning_demo
from app.domain.sales.demo import seed_sales_demo
from tests.service.test_masterdata_web import client, login_as, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db

PLAN = {"HX-Request": "true", "HX-Target": "plan-list"}
ASSIGN = {"HX-Request": "true", "HX-Target": "assign-list"}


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


def _eq(db: Session, code: str) -> Equipment:
    eq = db.scalar(select(Equipment).where(Equipment.code == code))
    assert eq is not None
    return eq


def test_m4_screens_open(m4: TestClient, db: Session) -> None:
    job = _job(db)
    page = ok(m4, "/production/plan")
    assert f"{job.code}-020" in page and "오늘 야간" in page and "내일 주간" in page
    assert 'href="/production/plan?process=OP00"' not in page  # 출력은 출력실
    assert "PR-01 1호기 하이델베르크 4색" in page and "확정" in page  # 관리번호 + 이름 (12/18)
    plates = ok(m4, "/production/plates")
    # 내일 주간 09:00 시작 → 필요 시각 = 09:00 − 2시간
    assert f"{job.code}-010" in plates and "07:00" in plates and "주간" in plates
    assert "자재 지연" in plates  # 회신 대기 자재
    wos = ok(m4, "/production/work-orders")
    assert f"{job.code}-020" in wos and "착수 가능" in wos
    assert "주간 · PR-01 1호기 하이델베르크 4색 1번 · 확정" in wos
    detail = ok(m4, f"/production/jobs/{job.id}")
    assert "작업지시서 출력" in detail and "주간 · PR-01 1호기 하이델베르크 4색 1번" in detail
    printed = ok(m4, f"/production/jobs/{job.id}/print")
    assert "작업지시서" in printed and f"{job.code}-080" in printed
    plates = ok(m4, "/production/plates")  # 디자인 › 출력 › 출력 작업 (12/25)
    assert 'href="/design/proofs"' in plates and 'href="/design/cip"' in plates
    assign = ok(m4, "/production/assign")
    assert "기계 배정" in assign and "09:00" in assign and f"{job.code}-020" in assign


def test_plan_row_then_confirm(m4: TestClient, db: Session) -> None:
    """줄마다 근무조를 고르면 저장 (작성) → [확정]으로 한 번에."""
    job = _job(db)
    wo = planning.wo_of(job, "OP04")
    assert wo is not None
    url = f"/production/plan/wo/{wo.id}"
    night = f"{clock.today().isoformat()}:night"
    r = m4.post(url, data={"slot": night, "equipment_id": ""}, headers=PLAN)
    assert r.status_code == 200 and "<html" not in r.text and "저장했어요" in toast(r)["message"]
    plan = db.scalar(select(WorkPlan).where(WorkPlan.work_order_id == wo.id))
    assert plan and plan.shift == "night" and plan.equipment_id is None and plan.status == "planned"
    r = m4.post("/production/plan/confirm", data={"process": "OP04"}, headers=PLAN)
    assert "1건 확정" in toast(r)["message"] and plan.status == "confirmed"
    r = m4.post(url, data={"slot": ""}, headers=PLAN)
    assert r.status_code == 200
    assert db.scalar(select(WorkPlan).where(WorkPlan.work_order_id == wo.id)) is None
    later = f"{(clock.today() + timedelta(days=3)).isoformat()}:day"
    r = m4.post(url, data={"slot": later}, headers=PLAN)
    assert toast(r)["tone"] == "error" and "오늘 야간" in toast(r)["message"]


def test_plan_filters_and_slot_loads(m4: TestClient, db: Session) -> None:
    """필터: 편성 가능 · 미확정 · 확정. 근무조 시간·건수는 공정 탭 줄 오른쪽 (12/16)."""
    job = _job(db)
    op04 = planning.wo_of(job, "OP04")
    assert op04 is not None
    page = ok(m4, "/production/plan?process=OP04")
    assert 'class="toolbar plan-head"' in page and "20:00~" in page and "09:00~" in page
    assert f"{op04.code}" in ok(m4, "/production/plan?process=OP04&view=ready")
    assert f"{op04.code}" not in ok(m4, "/production/plan?process=OP04&view=planned")
    night = f"{clock.today().isoformat()}:night"
    r = m4.post(
        f"/production/plan/wo/{op04.id}", data={"slot": night, "view": "ready"}, headers=PLAN
    )
    assert f"{op04.code}" not in r.text  # 편성 가능 목록에서 빠진다
    assert f"{op04.code}" in ok(m4, "/production/plan?process=OP04&view=planned")
    assert "<b>1</b>건" in ok(m4, "/production/plan?process=OP04")  # 오늘 야간 1건
    printing = planning.wo_of(job, "OP01")
    assert printing is not None
    confirmed = ok(m4, "/production/plan?process=OP01&view=confirmed")
    assert printing.code in confirmed
    assert printing.code not in ok(m4, "/production/plan?process=OP01&view=ready")


def test_blocked_row_shows_error_toast(m4: TestClient, db: Session) -> None:
    job = _job(db)
    wo = planning.wo_of(job, "OP04")
    assert wo is not None
    job.status, job.hold_reason = "hold", "디자인 변경"
    night = f"{clock.today().isoformat()}:night"
    r = m4.post(f"/production/plan/wo/{wo.id}", data={"slot": night}, headers=PLAN)
    t = toast(r)
    assert r.status_code == 200 and t["tone"] == "error" and "보류" in t["message"]


def test_lead_assigns_own_process_only(m4: TestClient, db: Session, make_user) -> None:
    """공정 팀장: 담당 공정의 확정 계획에만 기계·순서 (12/16)."""
    job = _job(db)
    printing = planning.wo_of(job, "OP01")
    assert printing is not None
    plan = db.scalar(select(WorkPlan).where(WorkPlan.work_order_id == printing.id))
    assert plan is not None and plan.status == "confirmed"
    lead = make_user(roles=("floor_lead",))
    as_lead = login_as(("floor_lead",), lambda roles: lead)
    assert "담당 공정이 없어요" in ok(as_lead, "/production/assign")
    p02 = _eq(db, "PR000002")
    url = f"/production/assign/{plan.id}"
    assert as_lead.post(url, data={"equipment_id": p02.id}).status_code == 403
    # 작업계획은 조회만 (작성·확정은 생산관리)
    assert 'hx-post="/production/plan/wo/' not in ok(as_lead, "/production/plan")
    assert as_lead.post(f"/production/plan/wo/{printing.id}", data={"slot": ""}).status_code == 403
    user = db.get(AppUser, lead.id)
    assert user is not None
    user.process_codes = "OP01"
    db.flush()
    page = ok(as_lead, "/production/assign")
    assert f"{job.code}-020" in page and 'name="equipment_id"' in page
    r = as_lead.post(url, data={"equipment_id": p02.id}, headers=ASSIGN)
    assert r.status_code == 200 and plan.equipment_id == p02.id
    r = as_lead.post(url, data={"move": "up"}, headers=ASSIGN)
    assert r.status_code == 200 and plan.seq == 1
    op04 = planning.wo_of(job, "OP04")
    assert op04 is not None
    planning.set_plan(db, op04, (clock.today(), "night"))
    planning.confirm(db)
    other = db.scalar(select(WorkPlan).where(WorkPlan.work_order_id == op04.id))
    assert other is not None
    assert as_lead.post(f"/production/assign/{other.id}", data={"move": "up"}).status_code == 403


def test_user_process_codes(m4: TestClient, db: Session, make_user) -> None:
    lead = make_user(roles=("floor_lead",))
    r = m4.post(
        f"/admin/users/{lead.id}",
        data={"name": lead.name, "process_codes": "op01 op05,OP01"},
        follow_redirects=False,
    )
    user = db.get(AppUser, lead.id)
    assert r.status_code == 303 and user and user.process_codes == "OP01, OP05"
    assert 'name="process_codes"' in ok(m4, f"/admin/users/{lead.id}")


def test_process_shift_fields(m4: TestClient, db: Session) -> None:
    from app.domain.masterdata.models import Process

    r = m4.post(
        "/masterdata/processes/OP04",
        data={
            "name": "톰슨",
            "unit_code": "SHT",
            "day_start": "830",
            "night_start": "",
            "shift_hours": "10",
            "inhouse_capable": "on",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text[:300]
    proc = db.get(Process, "OP04")
    assert (
        proc and proc.day_start == "08:30" and proc.night_start is None and proc.shift_hours == 10
    )
    r = m4.post(
        "/masterdata/processes/OP04",
        data={"name": "톰슨", "unit_code": "SHT", "day_start": "25:00"},
    )
    assert r.status_code == 422 and "09:00처럼" in r.text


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
    assert "긴급 다시 출력" in ok(m4, "/production/plates")


# ======================================== 12/23 계획 목록·배정 현황판·작업지시 보기


def test_plan_list_and_board(m4: TestClient, db: Session) -> None:
    plans = list(db.scalars(select(WorkPlan)).unique())
    assert plans
    p = plans[0]
    wo = p.work_order
    page = ok(m4, "/production/plan/list")
    assert "작업계획 목록" in page and wo.code in page
    assert planning.slot_label(p.plan_date, p.shift) in page
    page = ok(m4, f"/production/plan/list?process={wo.process_code}&status={p.status}")
    assert wo.code in page
    far = (clock.today() + timedelta(days=30)).isoformat()
    assert wo.code not in ok(m4, f"/production/plan/list?start={far}&end={far}")
    # 기간을 거꾸로 넣어도 바로잡는다
    page = ok(m4, f"/production/plan/list?start={far}&end={clock.today().isoformat()}")
    assert wo.code in page or p.plan_date < clock.today()

    # 배정 현황판 (12/23 수정): 공정 + 날짜 → 어제 야간·오늘 주간·야간·내일 주간 × 기계
    url = f"/production/board?process={wo.process_code}&day={p.plan_date.isoformat()}"
    board = ok(m4, url)
    assert "기계별 배정 현황판" in board and wo.code in board
    assert board.count('<th class="board-shift') == 4  # 어제 야간·오늘 주간·야간·내일 주간
    if p.equipment:
        assert p.equipment.label in board and "분" in board  # 기계별 부하
    before = (p.plan_date - timedelta(days=2)).isoformat()
    assert wo.code not in ok(m4, f"/production/board?process={wo.process_code}&day={before}")
    assert "board-table" in ok(m4, "/production/board")  # 첫 공정 · 오늘
    ok(m4, "/production/board?day=bad&process=nope")  # 잘못된 주소는 기본값


def test_work_order_views(m4: TestClient, db: Session) -> None:
    job = _job(db)
    page = ok(m4, "/production/work-orders")
    assert "진행 중" in page and "착수 조건 미충족" in page and "공정별 건수" in page
    wo = job.work_orders[0]
    assert wo.code in ok(m4, f"/production/work-orders?process={wo.process_code}")
    assert wo.code not in ok(m4, "/production/work-orders?view=done")
    assert wo.code in ok(m4, "/production/work-orders?view=all")
    ok(m4, "/production/work-orders?view=nope")
