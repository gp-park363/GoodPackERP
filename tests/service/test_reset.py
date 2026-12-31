"""영업부터 진행된 데이터 비우기 (12/22): 기준정보·판 구성·금형 대장·계정은 남긴다."""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.numbering import NumberSequence
from app.domain.masterdata.models import Asset, Customer, Item, Layout, Partner
from app.domain.old_demo import seed_old_demo as _seed
from app.domain.reset import clear_products, clear_sales_data, sales_tables
from app.domain.sales.models import Design, Quote, SalesOrder
from tests.service.test_masterdata_web import client  # noqa: F401  같은 픽스처


def _count(db: Session, model: type) -> int:
    return db.scalar(select(func.count()).select_from(model)) or 0


def test_clear_sales_data_keeps_master(db: Session) -> None:
    _seed(db, master=False)
    db.flush()
    kept = {m: _count(db, m) for m in (Item, Customer, Partner, Layout, Asset)}
    assert _count(db, Quote) and _count(db, SalesOrder) and _count(db, Design)
    confirmed = db.scalar(
        select(func.count()).select_from(Layout).where(Layout.blank_confirmed_at.is_not(None))
    )

    log = clear_sales_data(db)
    db.flush()

    for t in sales_tables():
        assert db.scalar(select(func.count()).select_from(t)) == 0, t.name
    assert {m: _count(db, m) for m in kept} == kept
    assert confirmed == db.scalar(
        select(func.count()).select_from(Layout).where(Layout.blank_confirmed_at.is_not(None))
    )
    assert db.scalar(select(func.count()).where(Layout.quote_id.is_not(None))) == 0
    assert not db.scalar(select(NumberSequence).where(NumberSequence.scope == "quote"))
    assert any("quote" in line for line in log)


def test_screens_open_after_clear(client, db: Session) -> None:  # noqa: F811
    from tests.service.test_masterdata_web import ok

    _seed(db, master=False)
    clear_sales_data(db)
    db.flush()
    for path in (
        "/",
        "/sales/quotes",
        "/sales/requests",
        "/sales/designs",
        "/sales/orders",
        "/design/register",
        "/design/dies",
        "/sales/requests/die",
        "/design/proofs",
        "/production/jobs",
        "/production/plan",
        "/production/plates",
        "/masterdata/items",
        "/masterdata/assets",
    ):
        ok(client, path)
    lay = db.scalars(select(Layout)).first()
    assert lay is not None
    ok(client, f"/masterdata/layouts/{lay.id}")
    item = db.scalars(select(Item).where(Item.category == "F")).first()
    assert item is not None
    ok(client, f"/masterdata/items/{item.id}")
    ok(client, f"/design/blanks/{item.id}")


def test_clear_products_keeps_materials(client, db: Session) -> None:  # noqa: F811
    """완제품·구성품·판 구성·목형까지 (12/22). 원지·자재·고객·협력사, 박·수지판 대장은 남긴다."""
    from tests.service.test_masterdata_web import ok

    _seed(db, master=False)
    db.flush()
    materials = db.scalar(
        select(func.count()).select_from(Item).where(Item.category.not_in(("F", "I")))
    )
    plates = db.scalar(select(func.count()).select_from(Asset).where(Asset.kind != "MD"))
    kept = {m: _count(db, m) for m in (Customer, Partner)}
    assert materials and _count(db, Layout)

    clear_products(db)
    db.flush()

    assert _count(db, Item) == materials and _count(db, Layout) == 0
    assert db.scalar(select(func.count()).select_from(Asset).where(Asset.kind == "MD")) == 0
    assert db.scalar(select(func.count()).select_from(Asset)) == plates
    assert {m: _count(db, m) for m in kept} == kept
    for path in (
        "/masterdata/items",
        "/masterdata/layouts",
        "/masterdata/assets",
        "/design/dies",
        "/masterdata/plate-assets",
        "/sales/quotes",
        "/sales/requests/die",
    ):
        ok(client, path)
