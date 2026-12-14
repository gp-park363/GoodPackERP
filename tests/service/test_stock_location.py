"""창고·위치와 재고 이동 (12/14): 창고 하나에 위치 여러 개, 공정 완료 재고, 이동 메뉴."""

from collections.abc import Callable, Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models
from app.core.auth.models import AppUser
from app.core.db import get_db
from app.core.errors import BusinessError, NotFoundError
from app.domain.costing.demo import finish_job
from app.domain.masterdata import service as md
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Asset, Location, Warehouse
from app.domain.material import stock
from app.domain.material.models import StockLot, StockMove
from app.domain.production.demo import seed_production_demo
from app.domain.production.models import Job
from app.domain.production.plan_demo import seed_planning_demo
from app.domain.sales.demo import seed_sales_demo
from app.web.erp.main import app
from app.web.erp.masters import specs
from app.web.erp.masters.engine import parse_row
from tests.service.test_auth import csrf_of, login

pytestmark = pytest.mark.db


@pytest.fixture
def produced(make_user: Callable[..., AppUser], db: Session) -> Job:
    assert seed_demo(db) and seed_sales_demo(db)
    assert seed_production_demo(db) and seed_planning_demo(db)
    job = db.scalar(select(Job))
    assert job is not None
    finish_job(db, job)
    return job


@pytest.fixture
def client(make_user: Callable[..., AppUser], db: Session) -> Iterator[Callable[..., TestClient]]:
    def override() -> Iterator[Session]:
        sp = db.begin_nested()
        try:
            yield db
            if sp.is_active:
                sp.commit()
        except Exception:
            if sp.is_active:
                sp.rollback()
            raise

    def make(*roles: str) -> TestClient:
        c = TestClient(app)
        app.dependency_overrides.pop(get_db, None)
        login(c, make_user(roles=roles))
        c.headers["X-CSRF-Token"] = csrf_of(c.get("/").text)
        app.dependency_overrides[get_db] = override
        return c

    yield make
    app.dependency_overrides.pop(get_db, None)


def test_locations_in_warehouse_and_die_location(db: Session) -> None:
    assert seed_demo(db)
    die = db.scalar(select(Warehouse).where(Warehouse.name == "목형창고"))
    assert die is not None
    codes = sorted(
        loc.full_code for loc in db.scalars(select(Location).where(Location.warehouse_id == die.id))
    )
    assert codes == ["WH02-A01", "WH02-A02", "WH02-A03"]
    a02 = db.scalar(select(Location).where(Location.full_code == "WH02-A02"))
    assert a02 is not None and a02.label == "목형창고 A02 (선반 A2)"
    # 목형·금형 보관 위치는 창고의 위치에서 고른다 (위치 키 = 창고코드-위치코드)
    f = specs.ASSETS.field("location_id")
    values = parse_row(db, specs.ASSETS, {"location_id": "WH02-A02"}, [f], partial=True)
    assert values["location_id"] == a02.id
    asset = db.scalar(select(Asset).where(Asset.code == "MD000012"))
    assert asset is not None and asset.location_id is not None


def test_finished_goods_land_in_process_stock_then_move(
    produced: Job, db: Session, client: Callable[..., TestClient]
) -> None:
    lots = list(
        db.scalars(
            select(StockLot).where(StockLot.lot_no.like(f"{produced.code}%"), StockLot.qty > 0)
        )
    )
    assert lots
    for lot in lots:  # 끝난 공정의 완료 재고 창고에 먼저 쌓인다
        assert lot.location is not None and lot.location.warehouse.process_code is not None
        assert lot.location.warehouse.name.endswith("완료")
    fg = db.scalar(select(Location).where(Location.full_code == "WH04-S01"))
    assert fg is not None

    page = client("shipping").get("/stock").text
    assert "재고 이동" in page and lots[0].lot_no in page and "고른 Lot 옮기기" in page
    assert "고른 Lot 옮기기" not in client("sales").get("/stock").text

    r = client("shipping").post(
        "/stock/move",
        data={f"lot-{lots[0].id}": "1", "to_location_id": str(fg.id), "note": "출하 준비"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert lots[0].location_id == fg.id
    mv = db.scalar(select(StockMove).where(StockMove.lot_id == lots[0].id))
    assert mv is not None and mv.to_location_id == fg.id and mv.qty == lots[0].qty
    assert mv.from_location is not None and mv.from_location.warehouse.process_code
    # 위치로 걸러 보기
    only = stock.lots(db, stock.StockFilter(location_id=fg.id))
    assert [x.id for x in only] == [lots[0].id]
    assert (
        client("sales")
        .post("/stock/move", data={f"lot-{lots[0].id}": "1", "to_location_id": str(fg.id)})
        .status_code
        == 403
    )
    with pytest.raises(NotFoundError):
        stock.move(db, [lots[0].id], 0)
    with pytest.raises(BusinessError, match="골라"):
        stock.move(db, [], fg.id)


def test_process_stock_location_created_once(db: Session) -> None:
    assert seed_demo(db)
    a = md.process_stock_location(db, "OP09")
    b = md.process_stock_location(db, "OP09")
    assert a.id == b.id and a.warehouse.process_code == "OP09" and a.full_code == "WP-OP09-01"


def test_master_screens(
    make_user: Callable[..., AppUser], db: Session, client: Callable[..., TestClient]
) -> None:
    assert seed_demo(db)
    c = client("sysadmin")
    page = c.get("/masterdata/locations").text
    assert "WH02-A01" in page and "위치 키" in page
    assert "공정 완료 재고" in c.get("/masterdata/warehouses/new").text
    r = c.post(
        "/masterdata/locations/new",
        data={"warehouse_id": "WH02", "code": "A04", "name": "선반 A4"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    loc = db.scalar(select(Location).where(Location.full_code == "WH02-A04"))
    assert loc is not None and loc.label == "목형창고 A04 (선반 A4)"
    assert "목형창고 A04" in c.get("/masterdata/assets/new").text  # 목형·금형 위치 선택지
