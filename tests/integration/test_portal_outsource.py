"""외주사 포털 화면 (통합 시나리오 15·16).

- 15: 싸바리 외주사가 수령 확인 → Split → 고객 직납 → 인수 사진 업로드
- 16: 외주 인쇄소가 공급사 직납 원단을 수령 확인 (수량 차이는 사유), ERP 입고 화면은 직납 표시
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock
from app.core.auth.models import AppUser
from app.core.db import get_db
from app.core.files import FileDownloadLog, LocalFileStorage
from app.domain.costing.demo import _plan, _receive_materials
from app.domain.masterdata.models import Item, RoutingLine
from app.domain.material import service as mat
from app.domain.material.models import PurchaseOrder, PurchaseOrderLine, Requirement, StockLot
from app.domain.mes import service as mes
from app.domain.mes.models import LotMove, OutsourceOrder, PieceLot
from app.domain.production.models import Job
from app.domain.sales.models import SalesOrder
from app.domain.shipping.models import Shipment
from app.web.erp.main import app as erp_app
from app.web.portal.main import app as portal_app
from tests.integration import builder as b
from tests.integration.test_scenarios import SABARI_DIRECT, _sabari
from tests.service.test_auth import csrf_of, login

pytestmark = pytest.mark.db

ME = mes.Actor(user_id=None)


def _override(db: Session) -> Callable[[], Iterator[Session]]:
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

    return override


def test_portal_sabari_split_and_direct_delivery(
    make_user: Callable[..., AppUser],  # db보다 먼저: 정리는 db 롤백 뒤 (외주사 행 참조)
    storage: LocalFileStorage,
    db: Session,
) -> None:
    user = make_user(roles=("partner_work",), partner=True)
    assert user.partner_id
    c = TestClient(portal_app)
    login(c, user)  # 로그인은 앱 자기 세션으로 (테스트 트랜잭션이 사용자 행을 잡지 않게)
    c.headers["X-CSRF-Token"] = csrf_of(c.get("/").text)
    erp = TestClient(erp_app)
    login(erp, make_user(roles=("sysadmin",)))
    w = b.world(db)
    box, lay = _sabari(w, "15-싸바리박스 (포털)", SABARI_DIRECT)
    for ln in db.scalars(select(RoutingLine).where(RoutingLine.item_id == box.id)):
        if ln.process_code in ("OP09", "OP08"):
            ln.partner_id = user.partner_id  # 로그인한 외주사가 싸바리·포장 외주처
    o = b.order(w, [(box, 1000, 2500)], layout_of={box.id: lay})
    (job,) = b.jobs_of(w, o)
    swo = mes.split_wo(job)
    assert swo is not None and swo.partner_id == user.partner_id
    os = mes.os_of(db, swo)
    assert os is not None

    # 사내: 원지 입고 → 소부·인쇄 → 외주 발주 → (외주사 수락) → 사급 출고
    _receive_materials(db, job)
    _plan(db, job)
    for wo in job.work_orders:
        if wo is swo:
            break
        qty = mes.input_qty(db, wo)
        mes.record_result(db, wo, ME, input_qty=qty, good_qty=qty)
    if os.status == "draft":  # 외주처 단가가 있으면 이미 자동 발송 (12/17)
        mes.send_os(db, os)
    them = mes.Actor(user_id=None, partner_id=user.partner_id, method="portal")
    mes.os_reply(db, os, them, "accept", start=clock.today(), finish=clock.today())
    move = mes.ship(db, swo, ME)
    db.flush()

    portal_app.dependency_overrides[get_db] = _override(db)
    erp_app.dependency_overrides[get_db] = _override(db)
    try:
        fid = _work_file(c, erp, db, user, os, job)
        _portal_flow(c, db, user, os, move, box, o, job)
        assert os.status == "done"
        assert c.get(f"/os/{os.id}/files/{fid}").status_code != 200  # 작업 끝나면 못 받음
        # ERP 출하 화면: 직납 외주처·인수 증빙·사진, 재고 화면은 외주처 보관 표시
        sh = db.scalar(select(Shipment).where(Shipment.direct_partner_id == user.partner_id))
        assert sh is not None
        page = erp.get(f"/shipping/shipments/{sh.id}").text
        assert "외주처 직납 인수 증빙" in page and "인수 사진" in page
        r = erp.get(f"/shipping/shipments/{sh.id}/proof")
        assert r.status_code == 200 and r.content.startswith(b"\xff\xd8")
        assert "테스트 협력사 보관" in erp.get("/inventory").text
        assert erp.get(f"/mes/split/{job.id}").status_code == 200
        r = erp.get(f"/mes/moves/{move.id}/photo")
        assert r.status_code == 200 and r.content.startswith(b"\xff\xd8")
    finally:
        portal_app.dependency_overrides.pop(get_db, None)
        erp_app.dependency_overrides.pop(get_db, None)


def _work_file(
    c: TestClient, erp: TestClient, db: Session, user: AppUser, os: OutsourceOrder, job: Job
) -> int:
    """목형실이 판 구성에 판배열 파일을 올리면 외주처 포털 작업 파일로 받고,
    다운로드 기록이 남는다 (G5, 12/17). 생산 Job 화면은 내려받기만."""
    erp.headers["X-CSRF-Token"] = csrf_of(erp.get("/").text)
    r = erp.post(
        f"/masterdata/layouts/{job.layout_id}/file",
        files={"file": ("판배열.pdf", b"%PDF-1.4 test", "application/pdf")},
        follow_redirects=False,
    )
    db.refresh(job.layout)
    file_id = job.layout.file_id
    assert r.status_code == 303 and file_id
    assert "판배열.pdf" in erp.get(f"/masterdata/layouts/{job.layout_id}").text
    assert "/layout-file" in erp.get(f"/production/jobs/{job.id}").text
    assert erp.get(f"/production/jobs/{job.id}/layout-file").content.startswith(b"%PDF")
    page = c.get(f"/os/{os.id}").text
    assert "작업 파일" in page and "판배열.pdf" in page
    r = c.get(f"/os/{os.id}/files/{file_id}")
    assert r.status_code == 200 and r.content.startswith(b"%PDF")
    log = db.scalar(
        select(FileDownloadLog)
        .where(FileDownloadLog.file_id == file_id)
        .order_by(FileDownloadLog.id.desc())
        .limit(1)
    )
    assert log is not None and log.partner_id == user.partner_id
    assert c.get(f"/os/{os.id}/files/{file_id + 1000}").status_code == 404
    return file_id


def _portal_flow(
    c: TestClient,
    db: Session,
    user: AppUser,
    os: OutsourceOrder,
    move: LotMove,
    box: Item,
    o: SalesOrder,
    job: Job,
) -> None:
    r = c.post(f"/os/{os.id}/receive/{move.id}", data={"received_qty": str(int(move.qty))},
               files={"photo": ("box.txt", b"x", "text/plain")},
               follow_redirects=False)  # fmt: skip
    assert r.status_code != 303 and move.status == "shipped"  # 사진은 이미지만
    r = c.post(f"/os/{os.id}/receive/{move.id}", data={"received_qty": str(int(move.qty))},
               files={"photo": ("box.jpg", b"\xff\xd8\xff\xe0box", "image/jpeg")},
               follow_redirects=False)  # fmt: skip
    assert r.status_code == 303 and job.wip_partner_id == user.partner_id
    assert move.photo_file_id is not None  # 수령 사진 (선택)
    page = c.get(f"/os/{os.id}").text
    assert "Split: 품목별 양품 확정" in page and "작업 실적" not in page
    sheets = int(move.qty)
    r = c.post(
        f"/os/{os.id}/split",
        data={"input_sheets": sheets, "done_sheets": sheets, f"good-{box.id}": sheets * 4,
              f"defect-{box.id}": 0},
        follow_redirects=False,
    )  # fmt: skip
    assert r.status_code == 303
    piece = db.scalar(select(PieceLot).where(PieceLot.job_id == job.id))
    assert piece is not None and piece.holder_partner_id == user.partner_id
    # 마지막 공정은 항상 포장 (12/23): 같은 외주처가 포장 실적까지 넣어야 완제품 재고
    assert not db.scalar(select(StockLot).where(StockLot.lot_no == piece.code))
    pack = next(w for w in job.work_orders if w.piece_lot_id == piece.id)
    pack_os = mes.os_of(db, pack)
    assert pack.process_code == "OP08" and pack_os is not None
    if pack_os.status == "draft":  # 단가가 없으면 사내가 확인하고 보낸다
        mes.send_os(db, pack_os)
    qty = str(int(piece.qty))
    r = c.post(f"/os/{pack_os.id}/result", data={"input_qty": qty, "good_qty": qty},
               follow_redirects=False)  # fmt: skip
    assert r.status_code == 303 and pack.status == "done"
    lot = db.scalar(select(StockLot).where(StockLot.lot_no == piece.code))
    assert lot is not None and lot.holder_partner_id == user.partner_id

    page = c.get(f"/os/{os.id}").text
    assert "고객 직납" in page and "직납 출고" in page
    assert o.customer.name not in page  # 직납도 고객명은 가리고 납품지만 (미결 12)
    assert "직납·인수 증빙" in c.get("/os").text
    r = c.post(f"/os/{os.id}/lots/{lot.id}/direct", data={"qty": "1000"}, follow_redirects=False)
    assert r.status_code == 303
    sh = db.scalar(select(Shipment).where(Shipment.direct_partner_id == user.partner_id))
    assert sh is not None and sh.status == "draft"
    assert "인수 증빙 올리기" in c.get(f"/os/{os.id}").text

    # 이미지가 아니면 거절, 사진을 올리면 출하 확정
    r = c.post(f"/os/{os.id}/shipments/{sh.id}/proof",
               files={"photo": ("a.txt", b"x", "text/plain")})  # fmt: skip
    assert r.status_code == 422 and sh.status == "draft"
    r = c.post(
        f"/os/{os.id}/shipments/{sh.id}/proof",
        data={"receiver_name": ""},
        files={"photo": ("sign.jpg", b"\xff\xd8\xff\xe0jpeg", "image/jpeg")},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert sh.status == "confirmed" and sh.proof_file_id is not None
    assert lot.qty == piece.qty - D(1000)
    assert not db.scalar(select(LotMove).where(LotMove.to_kind == "customer"))


def test_portal_direct_material_receipt(
    make_user: Callable[..., AppUser],  # db보다 먼저 (위와 같은 이유)
    db: Session,
) -> None:
    user = make_user(roles=("partner_work",), partner=True)
    assert user.partner_id
    c = TestClient(portal_app)
    login(c, user)
    c.headers["X-CSRF-Token"] = csrf_of(c.get("/").text)
    erp = TestClient(erp_app)
    login(erp, make_user(roles=("sysadmin",)))

    w = b.world(db)
    board = b.sheet(w, "S", "16-원단 (포털)", 420, flute="BD")
    steps: list[b.Step] = [("OP01", None, "V0002"), *b.OFFSET_STEPS[2:]]
    box = b.product(w, "16-원단 박스 (포털)", steps=steps, sheet_item=board)
    for ln in db.scalars(select(RoutingLine).where(RoutingLine.item_id == box.id)):
        if ln.process_code == "OP01":
            ln.partner_id = user.partner_id  # 로그인한 외주사가 외주 인쇄소
    b.confirm(w, box)
    lay = b.layout(w, [(box, 2)], sheet_item=board)
    b.design(w, box)
    o = b.order(w, [(box, 1000, 900)], layout_of={box.id: lay})
    (job,) = b.jobs_of(w, o)
    req = db.scalar(
        select(Requirement).where(Requirement.job_id == job.id, Requirement.item_id == board.id)
    )
    assert req is not None and req.po_line_id
    line = db.get(PurchaseOrderLine, req.po_line_id)
    assert line is not None
    po = db.get(PurchaseOrder, line.po_id)
    assert po is not None and po.deliver_partner_id == user.partner_id
    mat.send_po(db, po)
    supplier = mat.Actor(user_id=None, partner_id=po.partner_id)
    mat.accept(db, po, line, [(line.qty, clock.today())], supplier)
    d = line.deliveries[0]
    db.flush()

    portal_app.dependency_overrides[get_db] = _override(db)
    erp_app.dependency_overrides[get_db] = _override(db)
    try:
        page = erp.get("/purchase/receiving").text
        assert "직납 → 테스트 협력사" in page and "대리 수령 확인" in page
        assert "수령 확인할 직납 자재" in c.get("/").text
        got = int(line.qty) - 3
        r = c.post(f"/receipts/{d.id}", data={"received_qty": got}, follow_redirects=False)
        assert r.status_code == 422 and d.status == "confirmed"  # 차이 사유 없음
        r = c.post(f"/receipts/{d.id}", data={"received_qty": got, "diff_reason": "젖음 3매"},
                   follow_redirects=False)  # fmt: skip
        assert r.status_code == 303 and d.status == "received"
        lot = db.scalar(select(StockLot).where(StockLot.delivery_id == d.id))
        assert lot is not None and lot.holder_partner_id == user.partner_id and lot.qty == got
        assert job.wip_partner_id == user.partner_id
        assert "테스트 협력사 보관" in erp.get("/purchase/receiving").text
        assert c.post(f"/receipts/{d.id}", data={"received_qty": got}).status_code == 404
    finally:
        portal_app.dependency_overrides.pop(get_db, None)
        erp_app.dependency_overrides.pop(get_db, None)
