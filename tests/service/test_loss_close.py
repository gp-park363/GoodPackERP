"""손실 원가의 월 마감·손익 연동: 무산된 목형비 + 선발주 남는 수량 손실 (12.4·14.3)."""

from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401  모든 테이블 등록 (생산 훅 포함)
from app.core import clock, setting
from app.domain.costing import period
from app.domain.costing import service as costing
from app.domain.costing.models import CLOSE_STEPS
from app.domain.masterdata import service as md
from app.domain.material import preorder
from app.domain.material.models import Requirement
from app.domain.mes import service as mes
from app.domain.production import die
from app.domain.production.models import PrepTask
from app.domain.sales import request as rq
from app.domain.sales import service as sales
from app.domain.sales.demo import seed_sales_demo
from tests.service.test_die import _accepted_request, _partner
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처
from tests.service.test_mes import ME, _job, _wo, m5  # noqa: F401  같은 픽스처
from tests.service.test_preorder import PAPER, _confirm, _item, _order, _receive

pytestmark = pytest.mark.db

DIE_COST = D(300000)


def _preorder_loss(db: Session) -> Requirement:
    setting.set_value(db, setting.PREORDER_LEFTOVER, "loss")
    o = _order(db)
    req = preorder.create(db, o, _item(db, PAPER).id, D(1500))
    _confirm(db, o)
    _receive(db, req)
    assert req.loss_amount > 0
    return req


def _stopped_die(db: Session, option: str) -> PrepTask:
    req = _accepted_request(db)
    lay = rq.create_layout(db, req)
    md.confirm_layout(db, lay)
    task = die.order_die(db, lay, partner_id=_partner(db).id, cost=DIE_COST)
    rq.stop(db, req, "실주")
    die.decide_cost(db, task, option, "고객 변심")
    return task


@pytest.fixture
def demo(db: Session) -> Session:
    from app.domain.masterdata.demo import seed_demo

    assert seed_demo(db)
    assert seed_sales_demo(db)
    return db


def test_losses_summed_and_kept_at_cost_close(demo: Session) -> None:
    month = period.month_of(clock.today())
    pre = _preorder_loss(demo)
    task = _stopped_die(demo, "company")

    rows = costing.losses(demo, month)
    assert {r.kind for r in rows} == {"die", "preorder"}
    die_row = next(r for r in rows if r.kind == "die")
    assert die_row.ref == task.code and die_row.amount == DIE_COST and die_row.note == "고객 변심"
    total = DIE_COST + costing.won(pre.loss_amount)
    assert costing.loss_total(demo, month) == total
    assert costing.loss_total(demo, None) == total  # 전체 기간
    assert costing.losses(demo, "2000-01") == []
    assert costing.charges(demo, month) == []

    mc = costing.month_close(demo, month)
    for step in CLOSE_STEPS[: CLOSE_STEPS.index("cost") + 1]:
        costing.finish_step(demo, mc, step, None, "실사 확인" if step == "count" else None)
    assert mc.loss == total


def test_charge_is_not_a_loss(demo: Session) -> None:
    month = period.month_of(clock.today())
    task = _stopped_die(demo, "charge")
    assert costing.losses(demo, month) == []
    (row,) = costing.charges(demo, month)
    assert row.ref == task.code and row.kind == "charge" and row.amount == DIE_COST


def test_close_and_pnl_screens_show_losses(client: TestClient, db: Session) -> None:  # noqa: F811
    assert seed_sales_demo(db)
    pre = _preorder_loss(db)
    task = _stopped_die(db, "dispose")
    month = period.month_of(clock.today())

    close = ok(client, f"/costing/close?month={month}")
    assert "손실 원가" in close and "선발주 남는 수량" in close and task.code in close
    assert "목형비 (수주 무산)" in close and pre.item.code in close

    pnl = ok(client, f"/costing/pnl?month={month}")
    total = DIE_COST + costing.won(pre.loss_amount)
    assert "손실 반영 후 이익" in pnl and f"{int(total):,}" in pnl


def test_cancelled_job_costs_become_month_loss(m5: Session) -> None:  # noqa: F811
    month = period.month_of(clock.today())
    job = _job(m5)
    mes.record_result(m5, _wo(job, "OP00"), ME, input_qty=D(4), good_qty=D(4))
    mes.record_result(m5, _wo(job, "OP01"), ME, input_qty=D(1011), good_qty=D(1000))
    assert costing.losses(m5, month) == []  # 진행 중인 Job 비용은 손실이 아니다
    spent = sum((c.amount for c in costing.job_cost(m5, job).common), D(0))
    assert spent > 0

    msgs = sales.cancel_order(m5, job.order, "고객 취소")
    assert any("판 폐기" in m for m in msgs) and job.cancelled_at is not None
    (row,) = costing.losses(m5, month)
    assert row.kind == "job" and row.ref == job.code and row.amount == costing.won(spent)
    assert row.note == "고객 취소" and "판비" in row.label
    assert costing.losses(m5, "2000-01") == []
