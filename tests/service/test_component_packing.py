"""구성품 포장 방식 (12/24 결정 4): 공정 투입 = 결합 공정에서 소비, 별도 포장 = 공정에 넣지 않고
따로 포장해 완제품 출하 때 같이 싣고 출하 확정 때 재고 차감 (모자라면 있는 만큼, 알림)."""

from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core.errors import BusinessError
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item
from app.domain.material.models import StockLot
from app.domain.mes import service as mes
from app.domain.shipping import service as shipping
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처
from tests.service.test_packing import _pallet, _row, _to_last, seeded  # noqa: F401

pytestmark = pytest.mark.db


def _box(db: Session) -> Item:
    """공정이 있는 데모 박스 (생산 전)."""
    return next(
        it
        for it in db.scalars(select(Item).where(Item.category == "F").order_by(Item.id))
        if md.routing_lines(db, it.id)
    )


def _sticker(db: Session, name: str = "로고 스티커") -> Item:
    return md.create_item(db, "A", {"name": name, "sub_category": "ST"})


def test_packing_rules(seeded: Session) -> None:  # noqa: F811
    db = seeded
    box = _box(db)
    st = _sticker(db)
    comp = md.add_component(
        db, box, {"child_item_id": st.id, "qty": D(2), "packing": "separate",
                  "input_process_code": "OP10"},
    )  # fmt: skip
    assert comp.packing == "separate" and comp.input_process_code is None  # 공정에 넣지 않음
    # 데모 박스는 봉인 스티커가 이미 별도 포장 (12/26 데모)
    assert comp.id in [c.id for c in md.separate_components(db, box.id)]
    # 공정 투입으로 돌리면서 공정을 비우면 마지막 공정
    md.update_component(db, comp, {"packing": "input"})
    assert comp.input_process_code == md.routing_lines(db, box.id)[-1].process_code
    with pytest.raises(BusinessError, match="포장 방식"), db.begin_nested():
        md.update_component(db, comp, {"packing": "box"})
    md.update_component(db, comp, {"packing": "separate"})
    assert comp.input_process_code is None


def test_components_tab_edits_packing(client: TestClient, db: Session) -> None:  # noqa: F811
    from app.domain.masterdata.demo import seed_demo

    seed_demo(db)
    box = _box(db)
    st = _sticker(db)
    comp = md.add_component(
        db, box, {"child_item_id": st.id, "qty": D(1), "input_process_code": "OP10"}
    )
    assert comp.packing == "input"
    r = client.post(
        f"/masterdata/items/{box.id}/components/{comp.id}",
        data={"qty": "3", "packing": "separate"},
    )
    assert r.status_code == 200, r.text[-500:]
    assert comp.packing == "separate" and comp.qty == 3 and comp.input_process_code is None
    page = ok(client, f"/masterdata/items/{box.id}?tab=components")
    assert "포장 방식" in page and "별도 포장" in page


def test_separate_parts_ship_with_box(client: TestClient, db: Session) -> None:  # noqa: F811
    pt = _pallet(db, stock=5)
    job, last = _to_last(db)
    piece = mes.piece_of(db, last)
    assert piece is not None
    st = _sticker(db)
    md.add_component(db, piece.item, {"child_item_id": st.id, "qty": D(2), "packing": "separate"})
    # 공정에서 넣지 않는다: 마지막 공정 실적의 차감 대상이 아님, 화면엔 알림
    assert st.id not in mes.material_needs(db, last, D(10), D(10))
    assert "별도 포장" in ok(client, f"/mes/wo/{last.id}")
    assert "별도 포장" in ok(client, f"/production/jobs/{job.id}/print")
    qty = int(mes.input_qty(db, last))
    r = client.post(f"/mes/wo/{last.id}", data=_row(pt, qty), follow_redirects=False)
    assert r.status_code == 303
    assert "별도 포장: 로고 스티커" in ok(client, "/shipping")  # 출하 대기에 재고와 함께
    check = ok(client, f"/sales/orders/{job.order.id}?tab=check")
    assert "포장 방식" in check and "출하에서 같이 포장" in check
    line = next(ln for ln in job.order.lines if ln.item_id == piece.item_id)
    ready = next(r for r in shipping.ready_lines(db) if r.line.id == line.id)
    sh = shipping.create_shipment(db, job.order, {line.id: ready.can_ship})
    sl = sh.lines[0]
    need = sl.total_qty * 2
    lot = StockLot(lot_no="T-STK-1", item_id=st.id, qty=need - 5, unit_cost=D(10))
    db.add(lot)
    db.flush()
    (part,) = [p for p in shipping.separate_parts(db, sh) if p.comp.child_item_id == st.id]
    assert (part.need, part.on_hand, part.short) == (need, need - 5, 5)
    page = ok(client, f"/shipping/shipments/{sh.id}")
    assert "별도 포장" in page and "5EA 모자람" in page
    shipping.load(db, sh)
    r = client.post(f"/shipping/shipments/{sh.id}/confirm", follow_redirects=False)
    assert r.status_code == 303 and "ship_confirmed_short" in r.headers["location"]
    assert sh.status == "confirmed" and lot.qty == 0  # 있는 만큼 차감
    assert any(p.lot.id == lot.id and p.qty == need - 5 for p in sl.picks)
    assert sl.cost_amount is not None and sl.cost_amount >= (need - 5) * 10
    (part,) = [p for p in shipping.separate_parts(db, sh) if p.comp.child_item_id == st.id]
    assert part.taken == need - 5 and part.short == 5
    page = ok(client, f"/shipping/shipments/{sh.id}")
    assert "T-STK-1" not in page  # 완제품 Lot 표에는 안 나온다
