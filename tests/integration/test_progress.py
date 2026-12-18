"""전사 진행 현황 (12/18): 수주 건 한 줄, 칸 7개, 마감 전까지 보기, 진행 기록 합치기·알림."""

from __future__ import annotations

import json
from collections.abc import Callable
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import activity, clock, setting
from app.core.auth.models import AppUser
from app.core.notify import Notification
from app.domain.costing.demo import finish_job
from app.domain.costing.models import MonthClose
from app.domain.mes.models import PieceLot
from app.domain.progress import service as pg
from app.domain.shipping import service as shipping
from tests.integration import builder as b
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db
D = Decimal
CORR: list[b.Step] = [("OP05", None, None), ("OP06", None, None), ("OP07", None, None),
                      ("OP08", None, None)]  # fmt: skip


def _cells(row: pg.Row) -> dict[str, tuple[str, str]]:
    return {c.stage: (c.state, c.text) for c in row.cells}


def _order(db: Session):
    w = b.world(db)
    bd = b.sheet(w, "S", "B골 양면 원단", 900, flute="BD")
    box = b.product(
        w, "무지 골판지 진행", steps=CORR, sheet_item=bd, print_method="none", blank=(700, 1000)
    )
    b.confirm(w, box)
    lay = b.layout(w, [(box, 1)], sheet_item=bd)
    o = b.order(w, [(box, 1000, 900)], layout_of={box.id: lay})
    (job,) = b.jobs_of(w, o)
    return o, job, box


def test_order_row_from_release_to_shipment(db: Session) -> None:
    o, job, box = _order(db)
    row = pg.get_row(db, "order", o.id)
    assert row is not None
    cells = _cells(row)
    assert cells["quote"][0] == "na" and cells["design"] == ("na", "인쇄 없음")
    assert cells["die"][0] == "done" and cells["order"] == ("done", "생산 확정")
    assert cells["material"][0] == "doing"  # 원단 발주, 입고 전
    assert cells["production"][0] == "doing" and cells["production"][1].startswith("공정 0/")
    assert cells["ship"][0] == "todo"
    assert set(row.now_depts) == {"purchase", "production"}

    finish_job(db, job)  # 자재 입고 + 공정 실적
    db.flush()
    db.expire_all()
    cells = _cells(pg.get_row(db, "order", o.id))  # type: ignore[arg-type]
    assert cells["material"][0] == "done" and cells["production"][0] == "done"

    lot = db.scalar(select(PieceLot).where(PieceLot.job_id == job.id, PieceLot.item_id == box.id))
    assert lot is not None
    line = o.lines[0]
    sh = shipping.create_shipment(db, o, {line.id: line.qty})
    shipping.load(db, sh)
    shipping.confirm(db, sh, None)
    db.flush()
    db.expire_all()
    row = pg.get_row(db, "order", o.id)
    assert row is not None and row.done and row.finished_on == sh.ship_date

    # 마감 전까지: 출하 끝난 수주도 그달 마감 잠금 전까지 보인다
    keys = lambda show: {r.key for r in pg.board(db, pg.Filter(show=show))}  # noqa: E731
    assert row.key in keys("close") and row.key not in keys("open")
    db.add(MonthClose(month=f"{sh.ship_date:%Y-%m}", lock_at=clock.now()))
    db.flush()
    assert row.key not in keys("close") and row.key in keys("all")


def test_deadline_setting(db: Session) -> None:
    o, _job, _box = _order(db)
    o.due_date = clock.today()  # 오늘 납기: 생산(−1일)은 기한 지남, 출하(0일)는 주의
    db.flush()
    row = pg.get_row(db, "order", o.id)
    assert row is not None
    late = {c.stage: c.late for c in row.cells}
    assert late["production"] == "late" and late["ship"] == "warn" and row.late == "late"
    setting.set_value(db, pg.STAGE_DAYS, {"production": 0, "ship": 0, "material": 0})
    setting.set_value(db, pg.WARN_DAYS, 0)
    row = pg.get_row(db, "order", o.id)
    assert row is not None and {c.late for c in row.cells} == {"", "warn"}


def test_board_screen_and_log(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    o, job, _box = _order(db)
    activity.add(db, job, "인쇄기 점검으로 반나절 밀림")
    html = ok(client, "/progress")
    assert o.code in html and "진행 현황" in html
    assert "무지 골판지 진행" in ok(client, "/progress?dept=production")
    assert o.code not in ok(client, "/progress?dept=design")
    panel = ok(client, f"/progress/order-{o.id}")
    assert "인쇄기 점검으로 반나절 밀림" in panel  # Job 기록이 수주 줄에 모인다
    assert job.code in panel

    sales_user = make_user(roles=("sales",))
    r = client.post(
        f"/progress/order-{o.id}/log",
        data={"content": "고객이 출하 하루 당겨 달래요", "to": f"user:{sales_user.id}"},
    )
    assert r.status_code == 200, r.text[:300]
    assert (
        "고객이 출하 하루 당겨 달래요" in r.text
        and "1명에게 알렸어요" in json.loads(r.headers["HX-Trigger"])["toast"]["message"]
    )
    assert [lg.content for lg in o.logs][:1] == ["고객이 출하 하루 당겨 달래요"]
    note = db.scalar(
        select(Notification).where(
            Notification.kind == "progress_note",
            Notification.recipient_user_id == sales_user.id,
            Notification.channel == "in_app",
        )
    )
    assert note is not None and note.link == f"/progress?panel=/progress/order-{o.id}"
    # 빈 기록은 막는다
    assert client.post(f"/progress/order-{o.id}/log", data={"content": " "}).status_code == 422
    assert client.get("/progress/order-0").status_code == 404
