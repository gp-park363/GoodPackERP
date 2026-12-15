"""이름으로 검색해 고르기 (12/15): 화면은 이름, 서버로는 코드. 친 이름도 찾는다."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.domain.masterdata.models import CodeValue, Customer
from app.web.erp.masters.engine import Field, parse_value
from app.web.erp.masters.specs import CUSTOMER
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db


def test_ref_and_code_by_name(client: TestClient, db: Session) -> None:  # noqa: F811
    cust = db.scalars(select(Customer)).first()
    assert cust is not None
    f = Field("customer_id", "고객", "ref", ref=CUSTOMER)
    assert parse_value(db, f, cust.code, {}) == cust.id
    assert parse_value(db, f, cust.name, {}) == cust.id
    assert parse_value(db, f, f"{cust.name} ({cust.code})", {}) == cust.id
    with pytest.raises(ValueError, match="찾을 수 없어요"):
        parse_value(db, f, "없는 고객 이름", {})

    cv = db.scalars(select(CodeValue).where(CodeValue.is_active.is_(True))).first()
    assert cv is not None
    g = Field("x", "코드", "code", code_type=cv.type)
    assert parse_value(db, g, cv.name, {}) == cv.code
    assert parse_value(db, g, f"{cv.name} ({cv.code})", {}) == cv.code


def test_screens_use_name_search(client: TestClient, db: Session) -> None:  # noqa: F811
    page = ok(client, "/masterdata/items/new?category=F")
    assert 'x-data="combo"' in page and "이름으로 검색" in page and "<datalist" not in page
    assert 'x-data="combo"' in ok(client, "/sales/requests/new")
    assert 'x-data="combo"' in ok(client, "/masterdata/layouts/new")
