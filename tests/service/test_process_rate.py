"""사내 공정 단가: 소부 세부 공정을 비우면 CTP (12/17)."""

from decimal import Decimal as D

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.masterdata import service as md
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import ProcessDetail, ProcessRate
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
    other = md.check_process_rate(db, {"process_code": "OP01", "process_detail_id": None})
    assert other["process_detail_id"] is None  # 소부만


def test_demo_plate_rates_have_plate_type(db: Session) -> None:
    assert seed_demo(db)
    rows = db.scalars(
        select(ProcessRate).where(
            ProcessRate.process_code == "OP00", ProcessRate.partner_id.is_(None)
        )
    ).all()
    assert rows and all(r.process_detail_id is not None for r in rows)
