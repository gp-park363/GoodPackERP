"""생산 화면에서 Job을 고객·제품으로 알아보기 (12/22)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from tests.integration.test_progress import _order
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db
NAME = "무지 골판지 진행"


def test_production_screens_show_customer_and_product(
    client: TestClient,  # noqa: F811
    db: Session,
) -> None:
    o, job, _box = _order(db)
    wo = job.work_orders[0]
    customer = o.customer.name
    for path in (
        "/production/jobs",
        f"/production/jobs/{job.id}",
        "/production/work-orders",
        f"/production/plan?process={wo.process_code}",
        "/mes?view=all",
        f"/mes/wo/{wo.id}",
    ):
        page = ok(client, path)
        assert NAME in page, path
    ok(client, f"/production/assign?process={wo.process_code}")  # 확정 계획이 없어 비어 있음
    ok(client, "/production/plates?preview=1")
    ok(client, "/mes/wip")
    ok(client, "/outsource/orders?view=all")
    page = ok(client, "/production/jobs")
    assert customer in page and "<th>제품</th>" in page
    # 고객·제품으로 찾기
    for q in (NAME[:4], customer):
        assert job.code in ok(client, f"/production/jobs?q={q}"), q
    assert job.code not in ok(client, "/production/jobs?q=없는제품이름")


def test_production_screens_with_full_demo(
    client: TestClient,  # noqa: F811
    db: Session,
) -> None:
    """데모 전체(계획·출력·재공·외주가 있는 상태)에서 생산 화면이 제품 이름과 함께 열린다."""
    from sqlalchemy import select

    from app.domain.old_demo import seed_old_demo as _seed
    from app.domain.production.models import Job, WorkPlan

    _seed(db, master=False)
    db.flush()
    names = {ji.item.name for j in db.scalars(select(Job)) for ji in j.items}
    assert names
    plan = db.scalars(select(WorkPlan)).first()
    paths = ["/production/jobs", "/production/work-orders", "/production/plates", "/mes/wip",
             "/outsource/orders?view=all"]  # fmt: skip
    ok(client, "/mes?view=all")  # 데모엔 착수 가능한 작업지시가 없을 수 있다
    if plan is not None:
        code = plan.work_order.process_code
        paths += [f"/production/plan?process={code}", f"/production/assign?process={code}"]
    for path in paths:
        page = ok(client, path)
        assert any(n in page for n in names), path


def test_start_condition_follows_wo_status(
    client: TestClient,  # noqa: F811
    db: Session,
) -> None:
    """완료·작업 중 작업지시는 '착수 가능' 대신 그 상태를, 화면은 자동 갱신 (12/22)."""
    import re

    _o, job, _box = _order(db)
    first, second = job.work_orders[0], job.work_orders[1]
    first.status, second.status = "done", "working"
    db.flush()
    for path in ("/production/work-orders?view=all", f"/production/jobs/{job.id}"):
        page = ok(client, path)
        assert "data-live=" in page and "data-page-status" in page, path
        row = re.search(rf"{first.code}.*?</tr>", page, re.S)
        assert row and "착수 가능" not in row.group(0) and "완료" in row.group(0), path
        row = re.search(rf"{second.code}.*?</tr>", page, re.S)
        assert row and "착수함" in row.group(0), path
