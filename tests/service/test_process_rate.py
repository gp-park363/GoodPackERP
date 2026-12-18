"""사내 공정 단가: 소부 세부 공정을 비우면 CTP (12/17)."""

from decimal import Decimal as D

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.masterdata import service as md
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Item, ProcessDetail, ProcessRate
from app.web.erp.masters.engine import create_obj, update_obj
from app.web.erp.masters.specs import PROCESS_RATES


def _ctp(db: Session) -> int:
    pid = db.scalar(
        select(ProcessDetail.id).where(
            ProcessDetail.process_code == "OP00", ProcessDetail.code == "CTP"
        )
    )
    assert pid is not None
    return pid


def test_plate_rate_without_detail_is_ctp(db: Session) -> None:
    values = {"process_code": "OP00", "process_detail_id": None, "unit_code": "PLATE",
              "base_fee": D(0), "unit_price": D(14000), "min_charge": D(0)}  # fmt: skip
    rate = create_obj(db, PROCESS_RATES, values)
    assert rate.process_detail_id == _ctp(db)
    update_obj(db, PROCESS_RATES, rate, {"process_detail_id": None})
    assert rate.process_detail_id == _ctp(db)
    other = md.check_process_rate(db, {"process_code": "OP05", "process_detail_id": None})
    assert other["process_detail_id"] is None  # 소부·인쇄만


def test_demo_plate_rates_have_plate_type(db: Session) -> None:
    assert seed_demo(db)
    rows = db.scalars(
        select(ProcessRate).where(
            ProcessRate.process_code == "OP00", ProcessRate.partner_id.is_(None)
        )
    ).all()
    assert rows and all(r.process_detail_id is not None for r in rows)


def _detail_code(db: Session, detail_id: int | None) -> str | None:
    d = db.get(ProcessDetail, detail_id) if detail_id else None
    return d.code if d else None


def test_print_detail_follows_print_method(db: Session) -> None:
    """인쇄 세부 공정 = 인쇄 방식 (12/17): 사내 단가는 오프셋, 라우팅은 품목 인쇄 방식을 따른다."""
    assert seed_demo(db)
    inhouse = md.check_process_rate(db, {"process_code": "OP01", "partner_id": None})
    assert _detail_code(db, inhouse["process_detail_id"]) == "OFFSET"
    outsourced = md.check_process_rate(db, {"process_code": "OP01", "partner_id": 1})
    assert outsourced.get("process_detail_id") is None  # 외주는 공통 단가로 둘 수 있다

    box = db.scalar(select(Item).where(Item.code == "F001050002300"))
    assert box is not None
    printing = [ln for ln in md.routing_lines(db, box.id) if ln.process_code == "OP01"]
    assert [_detail_code(db, ln.process_detail_id) for ln in printing] == ["OFFSET"]
    md.update_item(db, box, {"print_method": "flexo"}, allow_duplicate=True)
    assert _detail_code(db, printing[0].process_detail_id) == "FLEXO"
    # 비우면 「기본」(오프셋)이 아니라 품목 인쇄 방식 (12/18)
    md.update_routing_line(db, printing[0], {"process_detail_id": None})
    assert _detail_code(db, printing[0].process_detail_id) == "FLEXO"


def _op07(db: Session, code: str) -> ProcessDetail:
    d = db.scalar(
        select(ProcessDetail).where(
            ProcessDetail.process_code == "OP07", ProcessDetail.code == code
        )
    )
    assert d is not None
    return d


def test_marked_default_detail(db: Session) -> None:
    """세부 공정 「기본」 (12/18): 접착 빈 줄 = 단면접착, 단가도 단면접착 줄.
    기본은 공정마다 하나."""
    from types import SimpleNamespace

    from app.domain.costing.service import _inhouse_rate
    from app.domain.masterdata.models import RoutingLine
    from app.domain.sales.service import _rate
    from app.web.erp.masters.specs import PROCESS_DETAILS

    assert seed_demo(db)
    m1, m3 = _op07(db, "M1"), _op07(db, "M3")
    assert m1.is_default and not m3.is_default
    assert md.marked_default_detail_id(db, "OP07") == m1.id
    assert _detail_code(db, md.marked_default_detail_id(db, "OP00")) == "CTP"
    assert _detail_code(db, md.marked_default_detail_id(db, "OP01")) == "OFFSET"

    box = db.scalar(select(Item).where(Item.code == "F001050002300"))
    assert box is not None
    glue = [ln for ln in md.routing_lines(db, box.id) if ln.process_code == "OP07"]
    assert [ln.process_detail_id for ln in glue] == [m1.id]
    md.update_routing_line(db, glue[0], {"process_detail_id": None})  # 비우면 다시 기본
    assert glue[0].process_detail_id == m1.id

    # 데모 사내 단가 (12/18): 단면접착 20원 · 삼면접착 30원, 세부 공정 없는 줄은 없다
    rates = db.scalars(
        select(ProcessRate).where(
            ProcessRate.process_code == "OP07", ProcessRate.partner_id.is_(None)
        )
    ).all()
    assert {(r.process_detail_id, r.unit_price) for r in rates} == {(m1.id, 20), (m3.id, 30)}
    blank = RoutingLine(process_code="OP07", process_detail_id=None, is_outsourced=False)
    rate = _rate(db, blank)
    assert rate is not None and rate.process_detail_id == m1.id
    wo = SimpleNamespace(process_code="OP07", process_detail_id=None)
    rate = _inhouse_rate(db, wo)  # type: ignore[arg-type]
    assert rate is not None and rate.process_detail_id == m1.id

    update_obj(db, PROCESS_DETAILS, m3, {"is_default": True})
    db.flush()
    db.refresh(m1)
    assert m3.is_default and not m1.is_default
