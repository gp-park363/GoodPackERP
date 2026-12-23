"""포장 정보·파렛트 (12/23 수정): 포장은 공정이 아니다. 마지막 공정(탈지·접착·조립) 실적에서
파렛트마다 박스 입수·박스 수·파렛트·장폭고를 넣는다. 외주로 끝나면(싸바리) 넣지 않고 파렛트를
외주처로 출고(용도 표시)한다."""

from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core.errors import BusinessError
from app.domain.costing.demo import finish_job
from app.domain.masterdata import service as md
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Item, PalletType, Partner
from app.domain.material.models import StockLot
from app.domain.mes import packing
from app.domain.mes import service as mes
from app.domain.mes.models import PackPallet, PalletMove, PieceLot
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


def _job(db: Session) -> Job:
    if not db.scalar(select(Job.id)):
        assert seed_sales_demo(db)
        assert seed_production_demo(db)
        assert seed_planning_demo(db)
    job = db.scalar(select(Job))
    assert job is not None
    return job


def _to_last(db: Session) -> tuple[Job, WorkOrder]:
    """데모 Job(박스: … 탈지 → 접착 → 조립)을 마지막 공정(조립) 직전까지."""
    job = _job(db)
    finish_job(db, job, stop_before_last=True)
    last = next(
        w for w in job.work_orders
        if w.piece_lot_id and w.status == "waiting" and mes.next_wo(db, w) is None
    )  # fmt: skip
    assert last.process_code == "OP10"
    return job, last


def _split_last(db: Session) -> tuple[Job, PieceLot]:
    """박스 라우팅을 탈지에서 끝나게 하고 Split까지: 품목별 포장 정보 대기."""
    job = _job(db)
    box = next(ji.item for ji in job.items if ji.demand_kind == "order")
    for ln in md.routing_lines(db, box.id):
        if ln.process.after_split:
            db.delete(ln)
    db.flush()
    finish_job(db, job)
    piece = next(p for p in db.scalars(select(PieceLot)) if p.item_id == box.id)
    return job, piece


@pytest.fixture
def seeded(db: Session) -> Session:
    assert seed_demo(db)
    return db


def test_last_process_takes_pack_info(seeded: Session) -> None:
    db = seeded
    pt = _pallet(db)
    job, last = _to_last(db)
    glue = next(w for w in job.work_orders if w.piece_lot_id and w.process_code == "OP07")
    assert packing.needs_pack(db, last) and not packing.needs_pack(db, glue)
    qty = int(mes.input_qty(db, last))
    full, rest = divmod(qty, 50 * 12)
    rows = [
        Row(pt.id, box_qty=50, boxes=12, length=1100, width=1100, height=1450, count=full),
        Row(pt.id, box_qty=50, boxes=rest // 50, loose=rest % 50, length=1100, width=1100,
            height=900),
    ]  # fmt: skip
    res, warnings = packing.record_packing(db, last, ME, rows)
    assert not [w for w in warnings if "파렛트" in w]  # (조립 자재 경고는 따로)
    assert res.good_qty == qty and res.input_qty == qty and last.status == "done"
    piece = mes.piece_of(db, last)
    assert piece is not None
    pallets = packing.piece_pallets(db, piece.id)
    assert [p.code for p in pallets] == [f"{piece.code}-P{i:02d}" for i in range(1, full + 2)]
    assert pallets[0].qty == 600 and pallets[-1].qty == rest
    assert pallets[-1].size_text.endswith("900")
    assert packing.stock(db)[pt.id] == 10 - (full + 1)
    use = db.scalar(select(PalletMove).where(PalletMove.kind == "use"))
    assert use is not None and use.qty == full + 1 and use.work_order_id == last.id
    fg = db.scalar(select(StockLot).where(StockLot.lot_no == piece.code))
    assert fg is not None and fg.qty == qty  # 완제품 재고
    assert piece.status == "done"


def test_pack_validation_and_stock_warning(seeded: Session) -> None:
    db = seeded
    pt = _pallet(db, stock=0)
    job, last = _to_last(db)
    with pytest.raises(BusinessError, match="한 줄 이상"):
        packing.record_packing(db, last, ME, [])
    with pytest.raises(BusinessError, match="어떤 파렛트"):
        packing.record_packing(db, last, ME, [Row(None, 50, 10, 1100, 1100, 1000)])
    with pytest.raises(BusinessError, match="장·폭·고"):
        packing.record_packing(db, last, ME, [Row(pt.id, 50, 10, 1100, 1100, None)])
    with pytest.raises(BusinessError, match="박스 입수"):
        packing.record_packing(db, last, ME, [Row(pt.id, 0, 10, 1100, 1100, 1000)])
    printing = next(w for w in job.work_orders if w.process_code == "OP01")
    with pytest.raises(BusinessError, match="포장 정보를 넣는 공정이 아니에요"):
        packing.record_packing(db, printing, ME, [Row(pt.id, 50, 10, 1100, 1100, 1000)])
    # 파렛트 재고가 없어도 실적은 들어가고 경고만 (입고를 나중에 넣을 수 있게)
    _, warnings = packing.record_packing(
        db, last, ME, [Row(pt.id, 10, 5, 1100, 1100, 800)], defect_qty=D(3), defect_reason="damage"
    )
    assert any("재고가 -1개" in w for w in warnings)
    res = mes.result_of(db, last)
    assert res is not None and res.good_qty == 50 and res.input_qty == 53


def test_split_last_pack_per_item(seeded: Session) -> None:
    """탈지가 마지막 공정: Split 뒤 품목별 포장 정보 (파렛트 합계 = 양품). 투입 속지는 없음."""
    db = seeded
    pt = _pallet(db)
    job, piece = _split_last(db)
    assert piece.status == "stocked"
    assert packing.pending(db, job.id) == [piece]  # 박스만 (속지는 구성품 소요)
    qty = int(piece.qty)
    with pytest.raises(BusinessError, match="양품"):
        packing.pack_piece(db, piece, [Row(pt.id, qty - 1, 1, 1100, 1100, 1000)])
    warnings = packing.pack_piece(db, piece, [Row(pt.id, qty, 1, 1100, 1100, 1000)])
    assert warnings == []
    (p,) = packing.piece_pallets(db, piece.id)
    assert p.code == f"{piece.code}-P01" and p.qty == qty
    assert packing.pending(db, job.id) == []
    with pytest.raises(BusinessError, match="포장 정보를 넣을 품목이 아니에요"):
        packing.pack_piece(db, piece, [Row(pt.id, qty, 1, 1100, 1100, 1000)])


def test_pallet_moves_and_out_purpose(seeded: Session) -> None:
    db = seeded
    pt = _pallet(db, stock=20)
    with pytest.raises(BusinessError, match="출고 용도"):
        packing.add_move(db, pt.id, "out", 5)
    with pytest.raises(BusinessError, match="받는 외주처"):
        packing.add_move(db, pt.id, "out", 5, purpose="outsource")
    sab = db.scalar(select(Partner).where(Partner.kind.in_(("outsource", "both"))))
    assert sab is not None
    mv = packing.add_move(db, pt.id, "out", 5, purpose="outsource", partner_id=sab.id)
    assert mv.purpose == "outsource"
    packing.add_move(db, pt.id, "out", 1, purpose="customer")
    with pytest.raises(BusinessError, match="조정 사유"):
        packing.add_move(db, pt.id, "adjust", -2)
    packing.add_move(db, pt.id, "adjust", -2, note="실사")
    with pytest.raises(BusinessError, match="0보다"):
        packing.add_move(db, pt.id, "in", 0)
    with pytest.raises(BusinessError, match="입고·출고·조정"):
        packing.add_move(db, pt.id, "use", 1)
    assert packing.add_move(db, pt.id, "in", 1, purpose="customer").purpose is None
    assert packing.stock(db)[pt.id] == 20 - 5 - 1 - 2 + 1


def test_routing_last_process_rule(seeded: Session) -> None:
    db = seeded
    box = next(
        i for i in db.scalars(select(Item).where(Item.category == "F"))
        if md.routing_lines(db, i.id)
    )  # fmt: skip
    assert md.routing_lines(db, box.id)[-1].process_code == "OP10"
    assert not md.routing_state(db, box.id).bad_last
    for ln in md.routing_lines(db, box.id):
        if ln.process_code in ("OP06", "OP07", "OP10"):
            md.delete_routing_line(db, ln)
    assert md.routing_lines(db, box.id)[-1].process_code == "OP05"
    assert md.routing_state(db, box.id).bad_last
    assert "마지막 공정" in (box.missing_fields or "")


def test_pallet_rows_form_parsing() -> None:
    rows = pallet_rows({
        "p-0-pallet": "3", "p-0-count": "4", "p-0-box_qty": "50", "p-0-boxes": "12",
        "p-0-loose": "", "p-0-length": "1100", "p-0-width": "1,100", "p-0-height": "1450",
        "p-1-pallet": "", "p-1-count": "1", "p-1-box_qty": "50", "p-1-boxes": "",
        "p-1-length": "", "p-1-width": "", "p-1-height": "",  # 빈 줄은 건너뜀
    })  # fmt: skip
    assert rows == [Row(3, 50, 12, 1100, 1100, 1450, loose=0, count=4)]


def _row(pt: PalletType, box_qty: int) -> dict[str, str]:
    return {
        "p-0-pallet": str(pt.id), "p-0-count": "1", "p-0-box_qty": str(box_qty), "p-0-boxes": "1",
        "p-0-length": "1100", "p-0-width": "1100", "p-0-height": "1200",
    }  # fmt: skip


def test_last_process_screen(client: TestClient, db: Session) -> None:  # noqa: F811
    pt = _pallet(db, stock=3)
    _, last = _to_last(db)
    page = ok(client, f"/mes/wo/{last.id}")
    assert "실적·포장 확정" in page and "파렛트 줄 추가" in page
    qty = int(mes.input_qty(db, last))
    r = client.post(f"/mes/wo/{last.id}", data=_row(pt, qty), follow_redirects=False)
    assert r.status_code == 303 and "packed" in r.headers["location"]
    done = ok(client, f"/mes/wo/{last.id}")
    assert "포장 정보" in done and "1,100×1,100×1,200" in done
    assert db.scalar(select(PackPallet).where(PackPallet.work_order_id == last.id))
    stock_page = ok(client, "/production/pallets")
    assert pt.name in stock_page and "포장 사용" in stock_page and "외주 공정용" in stock_page
    r = client.post(
        "/production/pallets",
        data={"pallet_type_id": str(pt.id), "kind": "out", "qty": "1", "purpose": "customer"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert packing.stock(db)[pt.id] == 3 - 1 - 1
    ok(client, f"/masterdata/pallets/{pt.id}")


def test_split_pack_screen(client: TestClient, db: Session) -> None:  # noqa: F811
    pt = _pallet(db, stock=3)
    job, piece = _split_last(db)
    assert "포장 정보 입력 대기" in ok(client, "/mes")
    page = ok(client, f"/mes/split/{job.id}")
    assert "포장 정보 입력" in page and "포장 정보 확정" in page
    r = client.post(
        f"/mes/split/{job.id}/pack/{piece.id}", data=_row(pt, int(piece.qty)),
        follow_redirects=False,
    )  # fmt: skip
    assert r.status_code == 303 and "packed" in r.headers["location"]
    assert packing.piece_pallets(db, piece.id)
    assert "포장 정보 확정" not in ok(client, f"/mes/split/{job.id}")


def test_shipment_pallets_invoice_and_return(client: TestClient, db: Session) -> None:  # noqa: F811
    """출하 지시에 파렛트 표시, 거래명세서 비고, 회수 대상 파렛트 회수 입고 (12/23)."""
    from app.domain.shipping import service as shipping

    pt = _pallet(db, stock=5)
    pt.returnable = True
    job, last = _to_last(db)
    qty = int(mes.input_qty(db, last))
    r = client.post(f"/mes/wo/{last.id}", data=_row(pt, qty), follow_redirects=False)
    assert r.status_code == 303
    piece = mes.piece_of(db, last)
    assert piece is not None
    order = job.order
    line = next(ln for ln in order.lines if ln.item_id == piece.item_id)
    ready = next(r for r in shipping.ready_lines(db) if r.line.id == line.id)
    sh = shipping.create_shipment(db, order, {line.id: ready.can_ship})
    lp = packing.shipment_pallets(db, sh)[sh.lines[0].id]
    assert [p.code for p in lp.pallets] == [f"{piece.code}-P01"]
    assert lp.summary == f"파렛트 {pt.name} 1"
    page = ok(client, f"/shipping/shipments/{sh.id}")
    assert "포장 정보" in page and f"{piece.code}-P01" in page
    assert "파렛트 회수" not in page  # 확정 전엔 회수 없음
    with pytest.raises(BusinessError, match="출하 확정한 건만"):
        packing.add_return(db, sh, pt.id, 1)
    shipping.load(db, sh)
    shipping.confirm(db, sh, None)
    assert f"파렛트 {pt.name} 1" in ok(client, f"/shipping/shipments/{sh.id}/invoice")
    rows = packing.return_rows(db, sh)
    assert [(r.shipped, r.returned, r.left) for r in rows] == [(1, 0, 1)]
    assert [o.shipment.id for o in packing.outstanding(db)] == [sh.id]
    stock_page = ok(client, "/production/pallets")
    assert "회수 대기" in stock_page and sh.code in stock_page
    page = ok(client, f"/shipping/shipments/{sh.id}")
    assert "파렛트 회수" in page and "회수 입고" in page
    before = packing.stock(db)[pt.id]
    r = client.post(
        f"/shipping/shipments/{sh.id}/pallet-return",
        data={"pallet_type_id": str(pt.id), "qty": "2"},
        follow_redirects=False,
    )
    assert r.status_code == 422 and "1개만 남았어요" in r.text  # 남은 것보다 많으면 막힘
    assert packing.stock(db)[pt.id] == before
    r = client.post(
        f"/shipping/shipments/{sh.id}/pallet-return",
        data={"pallet_type_id": str(pt.id), "qty": "1"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and "pallet_returned" in r.headers["location"]
    assert packing.stock(db)[pt.id] == before + 1
    mv = db.scalar(select(PalletMove).where(PalletMove.shipment_id == sh.id))
    assert mv is not None and mv.kind == "in" and mv.note == f"{sh.code} 회수"
    assert packing.outstanding(db) == []
    assert "다 회수" in ok(client, f"/shipping/shipments/{sh.id}")
    # 회수 대상이 아닌 파렛트는 회수 목록에 없음
    pt.returnable = False
    db.flush()
    assert packing.return_rows(db, sh) == []
