"""데모 제품 구성 (12/17): 고객 3곳, 생산 유형 4가지, 판 구성 모양 3가지 각 2개 이상,
코팅·후가공."""

from collections import Counter

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.masterdata import service as md
from app.domain.masterdata import tools
from app.domain.masterdata.catalog_demo import seed_catalog_demo
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Asset, Customer, Equipment, Item, Layout
from app.domain.production.plan_demo import seed_equipment_demo
from app.domain.sales.demo import seed_product_demo


def _shape(db: Session, lay: Layout) -> str:
    lines = lay.lines
    if len(lines) == 1 and lines[0].up == 2:
        return "제품 2"
    children = {c.child_item_id for c in md.components(db, lines[0].item_id)}
    if len(lines) == 2 and lines[1].item_id in children and lines[1].up == 2 * lines[0].up:
        return "제품 1 + 패딩 2"
    if len(lines) == 2 and all(ln.up == 2 for ln in lines) and lay.layout_type == "mixed":
        return "두 제품 각 2"
    return "기타"


def test_catalog_demo(db: Session) -> None:
    assert seed_demo(db) and seed_product_demo(db) and seed_equipment_demo(db)
    assert seed_catalog_demo(db)
    assert seed_catalog_demo(db) == []  # 두 번 넣지 않는다

    demo = ["데모 화장품", "데모 식품", "데모 전자"]
    custs = db.scalars(select(Customer).where(Customer.name.in_(demo))).all()
    assert len(custs) == 3
    cust_ids = [c.id for c in custs]
    items = db.scalars(
        select(Item).where(Item.customer_id.in_(cust_ids), Item.category.in_(("F", "I")))
    ).all()
    kinds = {("싸바리" if it.sabari else it.production_type) for it in items}
    assert {"paper", "board", "paper_board", "싸바리"} <= kinds
    assert all(it.status == "confirmed" and not it.is_incomplete for it in items)
    assert {bool(it.coating) for it in items} == {True, False}
    assert {bool(it.finishes) for it in items} == {True, False}

    # 제품 등록 때 생긴 독판은 판 구성으로 옮겨 중지된다 (12/24 판 먼저 구조)
    layouts = db.scalars(
        select(Layout).where(Layout.customer_id.in_(cust_ids), Layout.status != "stopped")
    ).all()
    assert all(it.plate in layouts for it in items)
    shapes = Counter(_shape(db, lay) for lay in layouts if lay.layout_version == 1)
    assert shapes["제품 1 + 패딩 2"] >= 2 and shapes["제품 2"] >= 2 and shapes["두 제품 각 2"] >= 2
    for lay in layouts:
        assert lay.status == "confirmed"
        assert md.layout_warnings(db, lay) == [], lay.code
        assert tools.missing(db, lay.id, tools.needed(db, lay)) == [], lay.code

    # n : 1: 2판 판배열이 1판의 목형을 같이 쓴다
    v2 = next(lay for lay in layouts if lay.layout_version == 2)
    die = tools.tool(db, v2.id, "MD")
    assert die is not None and len(tools.layouts_using(db, die)) == 2
    # 사급: 형압판·수지판이 외주처에 있다
    held = db.scalars(select(Asset).where(Asset.holder_partner_id.is_not(None))).all()
    assert {a.kind for a in held} == {"MT", "MP"}
    # 설비 ID·관리번호
    eqs = db.scalars(select(Equipment)).all()
    assert {e.kind for e in eqs} >= {"PR", "PL", "DC", "GL"}
    assert all(e.mgmt_no for e in eqs)
