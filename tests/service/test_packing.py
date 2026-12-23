"""포장 실적·파렛트 (12/23): 마지막 공정은 항상 포장, 파렛트마다 박스 입수·박스 수·파렛트·장폭고,
파렛트 재고(입고·출고·포장 사용·조정)."""

from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core.errors import BusinessError
from app.domain.costing.demo import finish_job
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import service as md
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Item, PalletType, RoutingLine
from app.domain.material.models import StockLot
from app.domain.mes import packing
from app.domain.mes import service as mes
from app.domain.mes.models import PackPallet, PalletMove
from app.domain.production.demo import seed_production_demo
from app.domain.production.models import Job, WorkOrder
from app.domain.production.plan_demo import seed_planning_demo
from app.domain.sales.demo import seed_sales_demo
from app.web.erp.routers.mes import pallet_rows
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db

ME = mes.Actor(user_id=None)
Row = packing.PalletRow


def _pallet(db: Session, code: str = "T-PLT", stock: int = 10) -> PalletType:
    pt = PalletType(code=code, name=f"{code} 목재", kind="KCC", material="wood",
                    length=1100, width=1100, height=150)  # fmt: skip
    db.add(pt)
    db.flush()
    if stock:
        packing.add_move(db, pt.id, "in", stock)
    return pt


def _to_pack(db: Session) -> tuple[Job, WorkOrder]:
    """데모 Job을 포장 직전까지 (조립까지 실적)."""
    if not db.scalar(select(Job.id)):
        assert seed_sales_demo(db)
        assert seed_production_demo(db)
        assert seed_planning_demo(db)
    job = db.scalar(select(Job))
    assert job is not None
    finish_job(db, job, stop_before_pack=True)
    pack = next(w for w in job.work_orders if w.process_code == "OP08" and w.piece_lot_id)
    assert pack.status == "waiting"
    return job, pack


@pytest.fixture
def seeded(db: Session) -> Session:
    assert seed_demo(db)
    return db


def test_packing_records_pallets_and_uses_stock(seeded: Session) -> None:
    db = seeded
    pt = _pallet(db)
    _, pack = _to_pack(db)
    qty = int(mes.input_qty(db, pack))
    full, rest = divmod(qty, 50 * 12)
    rows = [
        Row(pt.id, box_qty=50, boxes=12, length=1100, width=1100, height=1450, count=full),
        Row(pt.id, box_qty=50, boxes=rest // 50, loose=rest % 50, length=1100, width=1100,
            height=900),
    ]  # fmt: skip
    res, warnings = packing.record_packing(db, pack, ME, rows)
    assert warnings == []
    assert res.good_qty == qty and res.input_qty == qty and pack.status == "done"
    pallets = packing.pallets_of(db, pack.id)
    piece = mes.piece_of(db, pack)
    assert piece is not None
    assert [p.code for p in pallets] == [f"{piece.code}-P{i:02d}" for i in range(1, full + 2)]
    assert pallets[0].qty == 600 and pallets[-1].qty == rest
    assert pallets[-1].size_text.endswith("900")
    assert packing.stock(db)[pt.id] == 10 - (full + 1)
    use = db.scalar(select(PalletMove).where(PalletMove.kind == "use"))
    assert use is not None and use.qty == full + 1 and use.work_order_id == pack.id
    fg = db.scalar(select(StockLot).where(StockLot.lot_no == piece.code))
    assert fg is not None and fg.qty == qty  # 완제품 재고
    s = packing.summary(pallets)
    assert s is not None and s.pallets == full + 1 and s.qty == qty


def test_packing_validation_and_stock_warning(seeded: Session) -> None:
    db = seeded
    pt = _pallet(db, stock=0)
    job, pack = _to_pack(db)
    with pytest.raises(BusinessError, match="한 줄 이상"):
        packing.record_packing(db, pack, ME, [])
    with pytest.raises(BusinessError, match="어떤 파렛트"):
        packing.record_packing(db, pack, ME, [Row(None, 50, 10, 1100, 1100, 1000)])
    with pytest.raises(BusinessError, match="장·폭·고"):
        packing.record_packing(db, pack, ME, [Row(pt.id, 50, 10, 1100, 1100, None)])
    with pytest.raises(BusinessError, match="박스 입수"):
        packing.record_packing(db, pack, ME, [Row(pt.id, 0, 10, 1100, 1100, 1000)])
    glue = next(w for w in job.work_orders if w.process_code == "OP07")
    with pytest.raises(BusinessError, match="포장 공정"):
        packing.record_packing(db, glue, ME, [Row(pt.id, 50, 10, 1100, 1100, 1000)])
    # 파렛트 재고가 없어도 실적은 들어가고 경고만 (입고를 나중에 넣을 수 있게)
    _, warnings = packing.record_packing(
        db, pack, ME, [Row(pt.id, 10, 5, 1100, 1100, 800)], defect_qty=D(3), defect_reason="damage"
    )
    assert any("재고가 -1개" in w for w in warnings)
    res = mes.result_of(db, pack)
    assert res is not None and res.good_qty == 50 and res.input_qty == 53


def test_pallet_moves(seeded: Session) -> None:
    db = seeded
    pt = _pallet(db, stock=20)
    packing.add_move(db, pt.id, "out", 5)
    with pytest.raises(BusinessError, match="조정 사유"):
        packing.add_move(db, pt.id, "adjust", -2)
    packing.add_move(db, pt.id, "adjust", -2, note="실사")
    with pytest.raises(BusinessError, match="0보다"):
        packing.add_move(db, pt.id, "in", 0)
    with pytest.raises(BusinessError, match="입고·출고·조정"):
        packing.add_move(db, pt.id, "use", 1)
    assert packing.stock(db)[pt.id] == 13
    assert [packing.signed_qty(m) for m in packing.moves(db, pt.id)] == [-2, -5, 20]


def test_post_split_always_ends_with_pack(seeded: Session) -> None:
    db = seeded
    insert = db.scalar(select(Item).where(Item.category == "I"))
    assert insert is not None
    # 속지를 따로 팔면(수주 품목) 라우팅이 탈지에서 끝나도 탈지 > 포장
    order = SimpleNamespace(demand_kind="order", item_id=insert.id)
    steps = mes._post_split_steps(db, order, [])  # type: ignore[arg-type]
    assert [s.process_code for s in steps] == ["OP08"]
    # 상위 제품에 투입되는 속지(구성품 소요)는 포장 없이 재고 → 박스와 같이 포장
    bom = SimpleNamespace(demand_kind="bom", item_id=insert.id)
    assert mes._post_split_steps(db, bom, []) == []  # type: ignore[arg-type]


def test_routing_must_end_with_pack(seeded: Session) -> None:
    db = seeded
    box = next(
        i for i in db.scalars(select(Item).where(Item.category == "F"))
        if md.routing_lines(db, i.id)
    )  # fmt: skip
    assert not md.routing_state(db, box.id).pack_missing
    last = md.routing_lines(db, box.id)[-1]
    assert last.process_code == "OP08"
    md.delete_routing_line(db, last)
    assert md.routing_state(db, box.id).pack_missing
    assert "마지막 공정 포장" in (box.missing_fields or "")
    # 구성품은 탈지에서 끝나도 된다
    assert not md_rules.RoutingState(True, False, pack_missing=False).pack_missing
    insert = db.scalar(select(Item).where(Item.category == "I"))
    assert insert is not None
    lines = db.scalars(select(RoutingLine).where(RoutingLine.item_id == insert.id)).all()
    if lines:
        assert not md.routing_state(db, insert.id).pack_missing


def test_pallet_rows_form_parsing() -> None:
    rows = pallet_rows({
        "p-0-pallet": "3", "p-0-count": "4", "p-0-box_qty": "50", "p-0-boxes": "12",
        "p-0-loose": "", "p-0-length": "1100", "p-0-width": "1,100", "p-0-height": "1450",
        "p-1-pallet": "", "p-1-count": "1", "p-1-box_qty": "50", "p-1-boxes": "",
        "p-1-length": "", "p-1-width": "", "p-1-height": "",  # 빈 줄은 건너뜀
    })  # fmt: skip
    assert rows == [Row(3, 50, 12, 1100, 1100, 1450, loose=0, count=4)]


def test_pack_screen_and_pallet_page(client: TestClient, db: Session) -> None:  # noqa: F811
    pt = _pallet(db, stock=3)
    _, pack = _to_pack(db)
    page = ok(client, f"/mes/wo/{pack.id}")
    assert "포장 실적 확정" in page and "파렛트 줄 추가" in page
    qty = int(mes.input_qty(db, pack))
    r = client.post(
        f"/mes/wo/{pack.id}",
        data={
            "p-0-pallet": str(pt.id), "p-0-count": "1", "p-0-box_qty": str(qty), "p-0-boxes": "1",
            "p-0-length": "1100", "p-0-width": "1100", "p-0-height": "1200",
        },
        follow_redirects=False,
    )  # fmt: skip
    assert r.status_code == 303 and "packed" in r.headers["location"]
    done = ok(client, f"/mes/wo/{pack.id}")
    assert "포장 파렛트" in done and "1,100×1,100×1,200" in done
    assert db.scalar(select(PackPallet).where(PackPallet.work_order_id == pack.id))
    stock_page = ok(client, "/production/pallets")
    assert pt.name in stock_page and "포장 사용" in stock_page
    r = client.post(
        "/production/pallets",
        data={"pallet_type_id": str(pt.id), "kind": "in", "qty": "5"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert packing.stock(db)[pt.id] == 3 - 1 + 5
    ok(client, f"/masterdata/pallets/{pt.id}")
