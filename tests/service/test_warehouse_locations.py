"""창고 상세에서 위치 추가·수정·빼기 (12/15)."""

import json
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.masterdata.models import Item, Location, Warehouse
from app.domain.material.models import StockLot
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db
HX = {"HX-Request": "true"}


def _toast(r: Any) -> str:
    return json.loads(r.headers["HX-Trigger"])["toast"]["message"]


def test_locations_on_warehouse_detail(client: TestClient, db: Session) -> None:  # noqa: F811
    wh = db.scalar(select(Warehouse).order_by(Warehouse.id))
    assert wh is not None
    base = f"/masterdata/warehouses/{wh.id}/locations"
    page = ok(client, f"/masterdata/warehouses/{wh.id}")
    assert 'id="wh-locations"' in page and "위치 추가" in page

    # 추가
    r = client.post(base, data={"code": "Z99", "name": "시험 선반"}, headers=HX)
    assert r.status_code == 200 and _toast(r) == "위치 Z99을(를) 추가했어요"
    loc = db.scalar(select(Location).where(Location.warehouse_id == wh.id, Location.code == "Z99"))
    assert loc is not None and loc.full_code == f"{wh.code}-Z99" and loc.name == "시험 선반"
    assert f"{wh.code}-Z99" in r.text
    # 같은 코드는 막는다
    r = client.post(base, data={"code": "Z99"}, headers=HX)
    assert r.status_code == 422 and "이미 있어요" in _toast(r)

    # 수정 (코드·이름·사용)
    r = client.post(f"{base}/{loc.id}", data={"code": "Z98", "name": "바꾼 선반"}, headers=HX)
    db.refresh(loc)
    assert r.status_code == 200 and loc.code == "Z98" and loc.full_code == f"{wh.code}-Z98"
    assert loc.name == "바꾼 선반" and loc.is_active is False  # 체크 안 하면 사용 안 함

    # 재고에 쓴 위치는 못 뺀다
    item = db.scalar(select(Item).where(Item.category == "P"))
    assert item is not None
    lot = StockLot(lot_no="T-LOC-1", item_id=item.id, location_id=loc.id, qty=Decimal(1))
    db.add(lot)
    db.flush()
    r = client.post(f"{base}/{loc.id}/delete", headers=HX)
    assert r.status_code == 422 and "뺄 수 없어요" in _toast(r)
    assert db.get(Location, loc.id) is not None
    db.delete(lot)
    db.flush()
    r = client.post(f"{base}/{loc.id}/delete", headers=HX)
    assert r.status_code == 200 and _toast(r) == "위치를 뺐어요"
    assert db.scalar(select(Location).where(Location.id == loc.id)) is None
