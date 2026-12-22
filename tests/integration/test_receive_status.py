"""창고에 입고했는데 '미입고'로 남던 것 (12/22): 시트 자재 상태·편성 가능일·진행 현황."""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock
from app.domain.material import service as mat
from app.domain.material.models import Delivery, PurchaseOrder, PurchaseOrderLine
from app.domain.progress import service as pg
from tests.integration.test_progress import _cells, _order

pytestmark = pytest.mark.db
D = Decimal


def _line(db: Session, job) -> tuple[PurchaseOrder, PurchaseOrderLine]:
    (ln,) = db.scalars(select(PurchaseOrderLine).where(PurchaseOrderLine.job_id == job.id))
    po = db.get(PurchaseOrder, ln.po_id)
    assert po is not None
    return po, ln


def _confirm(db: Session, po: PurchaseOrder, ln: PurchaseOrderLine, *qtys: Decimal) -> None:
    if po.status == "draft":
        mat.send_po(db, po)
    mat.accept(db, po, ln, [(q, clock.today()) for q in qtys], mat.Actor(user_id=None))


def _fresh(db: Session) -> None:
    db.flush()
    db.expire_all()


def test_short_receipt_with_nothing_more_coming_counts_as_received(db: Session) -> None:
    o, job, _box = _order(db)
    po, ln = _line(db, job)
    _confirm(db, po, ln, ln.qty)
    (d,) = ln.deliveries
    mat.receive(db, d, d.qty - 5, None)  # 5매 덜 들어옴, 더 올 일정 없음
    _fresh(db)
    assert ln.status == "partial"
    assert mat.sheet_status(db, job)[0] == "received" and job.ready_date is not None
    assert [(i.code, q) for i, q in mat.sheet_short(db, job)] == [(ln.item.code, D(5))]
    cell = _cells(pg.get_row(db, "order", o.id))["material"]  # type: ignore[arg-type]
    assert cell == ("done", "입고 1/1 · 덜 들어옴 1")

    # 구매가 재납품 일정을 넣으면 다시 기다린다
    ln.deliveries.append(
        Delivery(seq=9, qty=D(5), confirmed_date=clock.today(),
                 first_confirmed_date=clock.today(), status="confirmed")
    )  # fmt: skip
    _fresh(db)
    assert mat.sheet_status(db, job)[0] == "confirmed" and mat.sheet_short(db, job) == []


def test_raised_order_qty_job_share_received(db: Session) -> None:
    """발주 수량을 늘려 남은 일정이 있어도, 이 Job 몫이 들어오면 입고."""
    o, job, _box = _order(db)
    po, ln = _line(db, job)
    need = ln.qty
    ln.qty = need + 100
    _confirm(db, po, ln, need, D(100))
    first = min(ln.deliveries, key=lambda x: x.seq)
    mat.receive(db, first, first.qty, None)
    _fresh(db)
    assert ln.status == "partial" and mat.sheet_status(db, job)[0] == "received"
    assert job.ready_date is not None and mat.sheet_short(db, job) == []
    cell = _cells(pg.get_row(db, "order", o.id))["material"]  # type: ignore[arg-type]
    assert cell[0] == "doing" and cell[1].startswith("입고 0/1")  # 발주 줄은 남은 100매 대기
