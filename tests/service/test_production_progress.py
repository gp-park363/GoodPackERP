"""생산관리 › 진행 현황 (12/23): Job을 공정 순서대로, 박스 규격·인쇄·공정 비고를 한 화면에서."""

import json
from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.auth.models import AppUser
from app.domain.masterdata.service import box_size_text
from app.domain.production import planning
from app.domain.production import progress as svc
from app.domain.production.demo import seed_production_demo
from app.domain.production.models import Job
from app.domain.production.plan_demo import seed_planning_demo
from app.domain.sales import notes as order_notes
from app.domain.sales.demo import seed_sales_demo
from tests.service.test_masterdata_web import client, login_as, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db

RESULTS = {"HX-Request": "true", "HX-Target": "results"}


@pytest.fixture
def m4(client: TestClient, db: Session) -> TestClient:  # noqa: F811
    assert seed_sales_demo(db)
    assert seed_production_demo(db)
    assert seed_planning_demo(db)
    return client


def _job(db: Session) -> Job:
    job = db.scalar(select(Job).order_by(Job.id))
    assert job is not None
    return job


def test_board_shows_jobs_in_process_order(m4: TestClient, db: Session) -> None:
    job = _job(db)
    row = svc.row_of(db, job)
    names = [s.name for s in row.steps]
    assert len(names) == len([w for w in job.work_orders if w.status != "cancelled"])
    # 라우팅 순서대로, 아무것도 안 했으면 첫 공정만 차례
    assert [s.state for s in row.steps][1:] == ["todo"] * (len(names) - 1)
    assert row.steps[0].state in ("ready", "blocked")

    page = ok(m4, "/production/progress")
    assert "진행 현황" in page and job.code in page
    assert f'href="/production/progress/{job.id}"' in page
    for n in names:
        assert n in page
    # 외주 공정은 칸 아래에 외주처 (12/23)
    for s in row.steps:
        if s.partners:
            assert f"외주 {s.partners[0]}" in page
    assert any(s.partners for s in row.steps), "데모 Job에 외주 공정이 있어야 한다"
    spec = row.specs[0]
    assert spec.item.name in page
    if box_size_text(spec.item):
        assert f"{box_size_text(spec.item)} mm" in page
    # 칼선(칼사이즈)·목형 관리번호 (12/23)
    assert "칼선 " in page
    if row.die:
        assert f"목형 {row.die.text}" in page
    # 생산관리 메뉴의 첫 탭
    assert 'href="/production/progress"' in page

    # 필터만 다시 그려도 매크로 오류 없이 (results 블록 안 import)
    r = m4.get("/production/progress?sort=customer", headers=RESULTS)
    assert r.status_code == 200 and job.code in r.text and "pg-customer" in r.text
    first = row.steps[0].process_code
    assert job.code in m4.get(f"/production/progress?process={first}", headers=RESULTS).text
    other = row.steps[-1].process_code
    assert job.code not in m4.get(f"/production/progress?process={other}", headers=RESULTS).text
    assert "조건에 맞는 Job이 없어요" in ok(m4, "/production/progress?q=없는제품이름")


def test_next_process_after_done(m4: TestClient, db: Session) -> None:
    job = _job(db)
    first = next(w for w in job.work_orders if w.piece_lot_id is None)
    first.status = "done"
    db.flush()
    row = svc.row_of(db, job)
    assert row.steps[0].state == "done"
    assert row.steps[1].state in ("ready", "doing", "blocked")
    assert all(s.state == "todo" for s in row.steps[2:])


def test_hold_blocks_current_step(m4: TestClient, db: Session) -> None:
    job = _job(db)
    job.status, job.hold_reason = "hold", "고객 요청"
    db.flush()
    row = svc.row_of(db, job)
    assert row.blocked and row.steps[0].state == "blocked"
    page = m4.get("/production/progress?blocked=1", headers=RESULTS).text
    assert job.code in page and "보류" in page


def test_panel_notes_and_log(
    m4: TestClient, db: Session, make_user: Callable[..., AppUser]
) -> None:
    job = _job(db)
    wo = planning.wo_of(job, planning.PRINT)
    assert wo is not None
    # 공정 비고 (12/26): 고객 발주 비고(판 이 공정)도 같이 보인다
    order_notes.ensure(db, job.order)
    order_notes.save(
        db, job.order, "plate", job.layout_id, "", [(wo.process_code, "별색 잉크 고객 견본 맞춤")]
    )
    db.flush()

    panel = ok(m4, f"/production/progress/{job.id}")
    assert wo.code in panel and "제품 사양" in panel and "박스 규격" in panel
    assert "별색 잉크 고객 견본 맞춤" in panel
    assert f"/production/progress/{job.id}/wo/{wo.id}/note" in panel

    r = m4.post(f"/production/progress/{job.id}/wo/{wo.id}/note", data={"note": "1호기만 사용"})
    assert r.status_code == 200 and 'id="pp-steps"' in r.text and 'value="1호기만 사용"' in r.text
    assert "비고를 저장했어요" in json.loads(r.headers["HX-Trigger"])["toast"]["message"]
    db.refresh(wo)
    assert wo.note == "1호기만 사용"
    board = ok(m4, "/production/progress")
    assert "1호기만 사용" in board and "별색 잉크 고객 견본 맞춤" in board
    # 현장 화면에도 보인다
    mes_page = ok(m4, f"/mes/wo/{wo.id}")
    assert "비고: 1호기만 사용" in mes_page and "비고: 별색 잉크 고객 견본 맞춤" in mes_page
    wo_list = ok(m4, "/production/work-orders")
    assert "비고: 1호기만 사용" in wo_list and "별색 잉크 고객 견본 맞춤" in wo_list

    too_long = m4.post(
        f"/production/progress/{job.id}/wo/{wo.id}/note", data={"note": "가" * (svc.NOTE_MAX + 1)}
    )
    assert too_long.status_code in (400, 422)

    r = m4.post(f"/production/progress/{job.id}/log", data={"content": "코팅 입고 하루 늦음"})
    assert r.status_code == 200 and "코팅 입고 하루 늦음" in r.text

    # 현장(조회)은 보기만: 비고 저장은 생산관리
    floor = login_as(("floor",), make_user)
    assert job.code in ok(floor, f"/production/progress/{job.id}")
    assert 'name="note"' not in ok(floor, f"/production/progress/{job.id}")
    denied = floor.post(f"/production/progress/{job.id}/wo/{wo.id}/note", data={"note": "x"})
    assert denied.status_code == 403


def test_die_mgmt_no(m4: TestClient, db: Session) -> None:
    """목형이 판 구성에 연결돼 있으면 관리번호 (12/23)."""
    from app.core import numbering
    from app.domain.masterdata import tools
    from app.domain.masterdata.models import Asset

    job = _job(db)
    die = Asset(
        code=numbering.next_number(db, "asset", kind="MD"),
        kind="MD",
        name="주니 합판 목형",
        mgmt_no="D-0458",
        customer_id=job.order.customer_id,
        status="active",
    )
    db.add(die)
    db.flush()
    tools.link(db, job.layout, die)
    assert svc.row_of(db, job).die == svc.Die("D-0458", "green", "주니 합판 목형")
    assert "목형 D-0458" in ok(m4, "/production/progress")
    assert "D-0458" in ok(m4, f"/production/progress/{job.id}")
