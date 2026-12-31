"""새 데모 (12/31): 새 기준정보 위에 견적·발주서를 단계별로."""

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.domain.demo import CASES, seed_new_demo
from app.domain.masterdata.base_seed import apply_prices, seed_base
from app.domain.production.models import Job
from app.domain.sales.models import DesignRequest, Quote, SalesOrder

pytestmark = pytest.mark.db


def test_new_demo(db: Session) -> None:
    seed_base(db)
    apply_prices(db)
    log = seed_new_demo(db)
    assert len(log) == 2 + len(CASES), log
    statuses = sorted(db.scalars(select(Quote.status)))
    assert statuses.count("draft") == 1 and statuses.count("sent") == 1
    assert statuses.count("lost") == 1 and statuses.count("won") == 3
    orders = sorted(db.scalars(select(SalesOrder.status)))
    assert orders == ["confirmed", "confirmed", "draft"]
    assert (db.scalar(select(func.count()).select_from(DesignRequest)) or 0) >= 2
    assert (db.scalar(select(func.count()).select_from(Job)) or 0) >= 1
    assert seed_new_demo(db) == []  # 두 번 넣지 않는다
