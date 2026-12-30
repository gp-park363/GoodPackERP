"""생산 오더(Job) 뒤 리비전 (12/25): 생산에 쓰인 품목·판은 읽기 전용, 바꾸려면 리비전·새 버전."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core.auth.service import create_user
from app.core.errors import BusinessError
from app.domain.board.models import BoardPost
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Layout
from app.domain.production import changes
from app.domain.sales.demo import seed_sales_demo
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처
from tests.service.test_release import BOX, _line, _released

pytestmark = pytest.mark.db


def test_item_in_job_is_read_only(client: TestClient, db: Session) -> None:  # noqa: F811
    assert seed_sales_demo(db)
    o, job = _released(db)
    item = _line(o, BOX).item
    assert md.in_production(db, item.id) and md.plate_in_production(db, job.layout_id)
    with pytest.raises(BusinessError, match="비고·포장 정보만"):
        md.update_item(db, item, {"height": (item.height or 0) + 5}, allow_duplicate=True)
    # 비고·포장 정보만 고친다 (12/26): 기본 정보 폼은 포장 칸만 열려 있다
    page = ok(client, f"/masterdata/items/{item.id}")
    assert "비고와 포장 정보</strong>만 고칠 수 있어요" in page and "포장 정보 저장" in page
    form = page.split('class="phone-view form mt-24"')[1]
    assert "박스당" in form, form[:3000]
    assert 'name="bundle_qty"' in form and "disabled" in form
    r = client.post(
        f"/masterdata/items/{item.id}",
        data={"name": "다른 이름", "bundle_qty": "40", "pallet_bundles": "30"},
    )
    assert r.status_code < 400
    db.refresh(item)
    assert item.bundle_qty == 40 and item.pallet_bundles == 30 and item.name != "다른 이름"
    # 공정은 생산관리도 품목에서 못 고친다 (Job 화면에서)
    routing = ok(client, f"/masterdata/items/{item.id}?tab=routing")
    assert "data-batch-row" not in routing and "Job 화면에서 조정해요" in routing
    ln = md.routing_lines(db, item.id)[0]
    r = client.post(
        f"/masterdata/items/{item.id}/routing/{ln.id}",
        data={"grid": "1", "seq": str(ln.seq)},
        headers={"HX-Request": "true"},
    )
    assert r.status_code >= 400
    # 판: 비고만, 연결된 목형·판은 바꾸거나 풀지 않는다
    lay_page = ok(client, f"/masterdata/layouts/{job.layout_id}")
    assert "생산에 쓰인 판이라" in lay_page and "칼사이즈 저장" not in lay_page
    comps = ok(client, f"/masterdata/items/{item.id}?tab=components")
    assert "구성품 넣기" not in comps and "변경·삭제 요청" not in comps
    # 판도 생산에 쓰였으면 새 버전으로
    r = client.post(f"/masterdata/layouts/{job.layout_id}/spec", data={})
    assert r.status_code >= 400

    # 리비전은 Job 전처럼 고친다
    new = md.revise_item(db, item)
    assert new.revision == item.revision + 1 and not md.in_production(db, new.id)
    md.update_item(db, new, {"height": (item.height or 0) + 5}, allow_duplicate=True)
    assert new.height != item.height


def test_revision_plate_history_and_swap(client: TestClient, db: Session) -> None:  # noqa: F811
    """리비전은 앞 판의 새 버전에 앉고, 이력 탭에 바뀐 칸, 진행
    중 고객 발주는 게시판 요청으로 바꾼다."""
    assert seed_sales_demo(db)
    create_user(db, "rv-appr", "생산리더", "test-password-1", roles=("planning", "production_lead"))
    o, job = _released(db)
    line = _line(o, BOX)
    item = line.item
    new = md.revise_item(db, item, "고객 문구 변경")
    plate = new.plate
    assert plate is not None and plate.id != job.layout_id and plate.serial == job.layout.serial
    assert {ll.item_id for ll in plate.lines} >= {new.id} and item.base_layout_id == job.layout_id
    assert plate.status == job.layout.status  # 판 사양이 같아 확정을 이어받는다
    md.update_item(db, new, {"height": (item.height or 0) + 10}, allow_duplicate=True)
    hist = ok(client, f"/masterdata/items/{new.id}?tab=revisions")
    assert "고객 문구 변경" in hist and item.code in hist and job.code in hist

    # 진행 중 고객 발주 라인 → 게시판 변경 요청 → 생산리더 승인 → 소부 전이면 새 리비전 라인
    page = ok(client, f"/sales/orders/{o.id}")
    assert "리비전으로 바꾸기" in page
    r = client.post(
        f"/sales/orders/{o.id}/lines/{line.id}/revision",
        data={"item_id": str(new.id), "reason": "고객 요청"},
    )
    assert r.status_code == 200
    (cr,) = [c for c in changes.pending(db, order_id=o.id) if c.kind == "revision_swap"]
    post = db.scalar(select(BoardPost).where(BoardPost.change_request_id == cr.id))
    assert post is not None and post.depts == ["planning"]
    changes.approve(db, cr, "확인")
    assert line.status == "cancelled" and post.status == "done"
    swapped = next(ln for ln in o.lines if ln.item_id == new.id)
    assert swapped.status == "registered" and swapped.qty == line.qty
    assert swapped.layout_id == plate.id and swapped.released_at is None


def test_plate_routing_locked_after_job(client: TestClient, db: Session) -> None:  # noqa: F811
    """판으로 Job이 만들어지면 판 공정(분할 전)도 잠긴다 (12/26): 화면·서버 모두."""
    assert seed_sales_demo(db)
    o, job = _released(db)
    item = _line(o, BOX).item
    lay = db.get(Layout, job.layout_id)
    assert lay is not None and md.plate_in_production(db, lay.id)
    pl = md.plate_routing_lines(db, lay.id)[0]
    with pytest.raises(BusinessError, match="생산에 쓰인 판이라"):
        md.update_routing_line(db, pl, {"seq": pl.seq + 1})
    with pytest.raises(BusinessError, match="생산에 쓰인 판이라"):
        md.delete_routing_line(db, pl)
    with pytest.raises(BusinessError, match="생산에 쓰인 판이라"):
        md.check_routing_update(db, pl, {"seq": pl.seq + 1})
    with pytest.raises(BusinessError, match="생산에 쓰인"):
        md.add_routing_line(db, item, {"process_code": "OP04"})
    page = ok(client, f"/masterdata/items/{item.id}?tab=routing")
    assert "생산에 쓰인 판 · 잠김" in page and f"/routing/{pl.id}/delete" not in page
    lay_page = ok(client, f"/masterdata/layouts/{lay.id}?tab=routing")
    assert "판 공정은 잠겼어요" in lay_page
    r = client.post(
        f"/masterdata/items/{item.id}/routing/{pl.id}/delete", headers={"HX-Request": "true"}
    )
    assert r.status_code >= 400


def test_plate_routing_lock_point_setting(client: TestClient, db: Session) -> None:  # noqa: F811
    """판 공정 잠금 시점은 운영 설정 (12/28): 기본 Job, die_order면 목형 발주(판 잠금) 때부터."""
    from app.core import setting

    assert seed_sales_demo(db)
    item = db.scalar(select(md.Item).where(md.Item.code == BOX))
    assert item is not None and item.base_layout_id
    lay = db.get(Layout, item.base_layout_id)
    assert lay is not None and not md.plate_in_production(db, lay.id)
    pl = md.plate_routing_lines(db, lay.id)[0]
    lay.locked_at = md.clock.now()  # 목형 발주로 잠긴 판
    db.flush()
    assert md.plate_routing_lock(db, lay.id) is None  # 기본(job): 아직 고친다
    md.update_routing_line(db, pl, {"seq": pl.seq + 1})
    setting.set_value(db, setting.ROUTING_LOCK_AT, "die_order")
    assert md.plate_routing_lock(db, lay.id) == "die_order"
    with pytest.raises(BusinessError, match="목형을 발주한 판이라"):
        md.update_routing_line(db, pl, {"seq": pl.seq + 1})
    page = ok(client, f"/masterdata/items/{item.id}?tab=routing")
    assert "목형을 발주한 판 · 잠김" in page
