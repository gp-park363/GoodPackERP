"""실적 나눠 넣기 (12/23): 사내 공정은 교대·일자별로 중간 실적을 넣고 마지막에 마감한다.
자재·구성품은 넣을 때마다 빼고, 재공·다음 공정은 마감 때 합계로. 외주·Split·소부는 한 번에."""

from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core.errors import BusinessError
from app.domain.costing import demo as cdemo
from app.domain.masterdata.demo import seed_demo
from app.domain.material.models import StockLot
from app.domain.mes import packing
from app.domain.mes import service as mes
from app.domain.mes.models import LotUsage
from app.domain.production import planning
from app.domain.production.models import Job, WorkOrder
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처
from tests.service.test_packing import _job, _pallet, _to_last

pytestmark = pytest.mark.db

ME = mes.Actor(user_id=None)


@pytest.fixture
def seeded(db: Session) -> Session:
    assert seed_demo(db)
    return db


def _first_sheet_wo(db: Session) -> tuple[Job, WorkOrder]:
    """데모 Job의 소부를 끝내고, 그다음 사내 시트 공정(인쇄)을 돌려준다."""
    job = _job(db)
    cdemo._receive_materials(db, job)
    cdemo._plan(db, job)
    for wo in job.work_orders:
        if wo.piece_lot_id is not None or wo.status == "done":
            continue
        if wo.process_code == planning.PLATE:
            mes.record_result(db, wo, ME, input_qty=wo.planned_qty, good_qty=wo.planned_qty)
            continue
        assert not wo.is_outsourced and mes.can_split_entry(wo)
        return job, wo
    raise AssertionError("사내 시트 공정이 없어요")


def _used(db: Session, res_id: int) -> D:
    return db.scalar(
        select(LotUsage.qty).where(LotUsage.result_id == res_id, LotUsage.kind == "consume")
    ) or D(0)


def test_sheet_process_in_shifts(seeded: Session) -> None:
    db = seeded
    job, wo = _first_sheet_wo(db)
    plan_qty = mes.input_qty(db, wo)
    wip_before = job.wip_qty
    a, _ = mes.record_result(
        db, wo, ME, input_qty=D(600), good_qty=D(590), defect_qty=D(10),
        defect_reason="print", note="야간조", close=False,
    )  # fmt: skip
    # 작업 중: 재공·다음 공정은 그대로, 원지는 이번 몫만 뺐다
    assert wo.status == "working" and job.wip_qty == wip_before
    assert _used(db, a.id) == 600
    nxt = mes.next_wo(db, wo)
    assert nxt is not None
    with pytest.raises(BusinessError, match="앞 공정"):
        mes.record_result(db, nxt, ME, input_qty=D(1), good_qty=D(1))
    # 마지막 몫과 함께 마감: 재공 = 양품 합계
    rest = plan_qty - 600
    mes.record_result(db, wo, ME, input_qty=rest, good_qty=rest)
    assert wo.status == "done" and job.wip_qty == 590 + rest
    t = mes.totals(db, wo)
    assert t is not None and (t.count, t.input_qty, t.defect_qty) == (2, plan_qty, 10)
    with pytest.raises(BusinessError, match="이미 실적"):
        mes.record_result(db, wo, ME, input_qty=D(1), good_qty=D(1), close=False)


def test_input_once_then_carry(seeded: Session) -> None:
    """투입은 한 번에 (예: 2,606), 양품·불량은 나눠서: 남은 수량은 투입 0으로 이어서 넣는다."""
    db = seeded
    job, wo = _first_sheet_wo(db)
    total = mes.input_qty(db, wo)
    a, _ = mes.record_result(db, wo, ME, input_qty=total, good_qty=D(1000), defect_qty=D(6),
                             defect_reason="print", close=False)  # fmt: skip
    t = mes.totals(db, wo)
    assert t is not None and t.carry == total - 1006
    assert _used(db, a.id) == total  # 원지는 투입한 만큼 한 번
    with pytest.raises(BusinessError, match="앞서 투입하고 남은"):
        mes.record_result(db, wo, ME, input_qty=D(0), good_qty=t.carry + 1)
    b, _ = mes.record_result(db, wo, ME, input_qty=D(0), good_qty=t.carry)
    assert _used(db, b.id) == 0  # 투입을 다시 빼지 않는다
    t = mes.totals(db, wo)
    assert t is not None and (t.input_qty, t.good_qty, t.defect_qty) == (total, total - 6, 6)
    assert wo.status == "done" and job.wip_qty == total - 6


def test_close_only_and_undo(seeded: Session) -> None:
    db = seeded
    job, wo = _first_sheet_wo(db)
    sheet_lot = db.scalar(select(StockLot).where(StockLot.item_id == job.layout.sheet_item_id))
    assert sheet_lot is not None
    before = sheet_lot.qty
    with pytest.raises(BusinessError, match="수량을 확인"):  # 넣은 실적 없이 0 마감은 안 됨
        mes.record_result(db, wo, ME, input_qty=D(0), good_qty=D(0))
    mes.record_result(db, wo, ME, input_qty=D(500), good_qty=D(500), close=False)
    mes.record_result(db, wo, ME, input_qty=D(300), good_qty=D(290), defect_qty=D(10),
                      defect_reason="print", close=False)  # fmt: skip
    # 잘못 넣은 마지막 몫 취소: 원지가 돌아오고, 하나 남았으니 작업 중
    mes.undo_part(db, wo, ME)
    db.refresh(sheet_lot)
    assert wo.status == "working" and len(mes.results_of(db, wo)) == 1
    assert sheet_lot.qty == before - 500
    mes.undo_part(db, wo, ME)
    assert wo.status == "waiting" and wo.started_at is None and mes.totals(db, wo) is None
    db.refresh(sheet_lot)
    assert sheet_lot.qty == before
    with pytest.raises(BusinessError, match="마감 전"):
        mes.undo_part(db, wo, ME)
    # 넣은 실적만으로 마감 (수량 0)
    mes.record_result(db, wo, ME, input_qty=D(800), good_qty=D(795), defect_qty=D(5),
                      defect_reason="print", close=False)  # fmt: skip
    mes.record_result(db, wo, ME, input_qty=D(0), good_qty=D(0))
    assert wo.status == "done" and job.wip_qty == 795
    with pytest.raises(BusinessError, match="마감 전"):
        mes.undo_part(db, wo, ME)


def test_outsourced_and_plate_take_one_entry(seeded: Session) -> None:
    db = seeded
    job = _job(db)
    plate = planning.wo_of(job, planning.PLATE)
    assert plate is not None and not mes.can_split_entry(plate)
    swo = mes.split_wo(job)
    assert swo is not None and not mes.can_split_entry(swo)
    with pytest.raises(BusinessError, match="한 번에"):
        mes.record_result(db, plate, ME, input_qty=D(1), good_qty=D(1), close=False)


def test_last_process_shifts_then_pack(seeded: Session) -> None:
    db = seeded
    pt = _pallet(db)
    _, last = _to_last(db)
    qty = int(mes.input_qty(db, last))
    mes.record_result(db, last, ME, input_qty=D(1000), good_qty=D(1000), close=False)
    assert last.status == "working" and packing.needs_pack(db, last)
    piece = mes.piece_of(db, last)
    assert piece is not None and piece.status != "done"
    # 파렛트는 전체 양품을 담는다: 합계가 넣은 양품보다 적으면 막는다
    small = [packing.PalletRow(pt.id, box_qty=50, boxes=10, length=1, width=1, height=1)]
    with pytest.raises(BusinessError, match="보다 적어요"):
        packing.record_packing(db, last, ME, small)
    rows = [packing.PalletRow(pt.id, box_qty=qty, boxes=1, length=1100, width=1100, height=900)]
    res, _ = packing.record_packing(db, last, ME, rows)
    assert res.good_qty == qty - 1000 and last.status == "done"
    t = mes.totals(db, last)
    assert t is not None and t.good_qty == qty and piece.qty == qty
    lot = db.scalar(select(StockLot).where(StockLot.lot_no == piece.code))
    assert lot is not None and lot.qty == qty


def test_screens(client: TestClient, db: Session) -> None:  # noqa: F811
    _, wo = _first_sheet_wo(db)
    page = ok(client, f"/mes/wo/{wo.id}")
    assert "중간 실적 저장" in page and "실적 확정·마감" in page
    res = client.post(f"/mes/wo/{wo.id}", data={"input_qty": "400", "good_qty": "400",
                                                "defect_qty": "0", "part": "1"},
                      follow_redirects=False)  # fmt: skip
    assert res.status_code == 303 and res.headers["location"].startswith(f"/mes/wo/{wo.id}")
    page = ok(client, f"/mes/wo/{wo.id}")
    assert "작업 중" in page and "1번 넣음" in page and "마지막 중간 실적 취소" in page
    assert "더 넣지 않고 마감" in page
    assert "작업 중" in ok(client, "/mes?view=all")
    assert client.post(f"/mes/wo/{wo.id}/close", follow_redirects=False).status_code == 303
    db.expire_all()
    assert db.get(WorkOrder, wo.id).status == "done"  # type: ignore[union-attr]
    assert "실적 (확정)" in ok(client, f"/mes/wo/{wo.id}")


def test_split_wo_link_opens_split_screen(client: TestClient, db: Session) -> None:  # noqa: F811
    """작업계획·작업지시 목록의 탈지(Split) 작업지시 링크 → Split 화면 (12/23)."""
    job = _job(db)
    swo = mes.split_wo(job)
    assert swo is not None
    r = client.get(f"/mes/wo/{swo.id}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/mes/split/{job.id}"
    assert "Split" in ok(client, f"/mes/split/{job.id}")


def test_post_split_work_shows_in_plan_and_lists(client: TestClient, db: Session) -> None:  # noqa: F811
    """Split 뒤 품목별 공정(접착·조립)도 작업계획·작업지시·진행 중 Job에 나온다 (12/23)."""
    _, last = _to_last(db)  # 조립만 남김 (Job 상태 = split)
    job = mes.job_of(db, last)
    assert job.status == "split"
    assert last in planning.plannable(db, last.process_code)
    assert planning.plan_blocked(db, last) is None
    assert last.code in ok(client, "/production/work-orders")
    assert last.code in ok(client, f"/production/plan?process={last.process_code}")
    assert job.code in ok(client, "/production/jobs")
    # 품목별 공정까지 다 끝나면 빠진다
    mes.record_result(db, last, ME, input_qty=last.planned_qty, good_qty=D(0),
                      defect_qty=last.planned_qty, defect_reason="print")  # fmt: skip
    assert last not in planning.plannable(db)
    assert job.code not in ok(client, "/production/jobs")
