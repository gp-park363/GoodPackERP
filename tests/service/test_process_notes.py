"""12/26 공정 비고: 판·제품 비고 탭(기본 + 공정), 고객 발주로
복사·고객 발주에서 고치기, 작업지시에 보이기."""

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item, ProcessNote
from app.domain.production.models import WorkOrder
from app.domain.sales import notes as order_notes
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import OrderNote
from app.domain.sales.notes import NoteBook
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처
from tests.service.test_release import BOX, _line, _released, demo  # noqa: F401

pytestmark = pytest.mark.db


def _toast(r) -> str:  # type: ignore[no-untyped-def]
    return str(json.loads(r.headers["HX-Trigger"])["toast"]["message"])


def _box(db: Session) -> Item:
    box = db.scalar(select(Item).where(Item.code == BOX))
    assert box is not None and box.plate is not None
    return box


def test_notes_tabs_save(client: TestClient, db: Session) -> None:  # noqa: F811
    assert seed_sales_demo(db)
    box = _box(db)
    page = ok(client, f"/masterdata/items/{box.id}?tab=notes")
    assert 'hx-post="/masterdata/items/' in page and "공정 비고 추가" in page
    # 기본 정보에는 비고 칸이 없다, 공정 탭에도 줄마다 비고가 없다
    assert 'name="note"' not in ok(client, f"/masterdata/items/{box.id}")
    assert "grid-note" not in ok(client, f"/masterdata/items/{box.id}?tab=routing")
    r = client.post(
        f"/masterdata/items/{box.id}/notes",
        data={
            "note": "제품 기본",
            "process_code": ["OP05", "OP05", "OP02"],
            "text": ["탈지 주의", "둘째", ""],  # 같은 공정은 합치고, 빈 글은 버린다
        },
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200 and _toast(r) == "비고를 저장했어요"
    db.refresh(box)
    assert box.note == "제품 기본"
    assert [(n.process_code, n.text) for n in md.process_notes(db, box)] == [
        ("OP05", "탈지 주의\n둘째")
    ]
    lay = box.plate
    r = client.post(
        f"/masterdata/layouts/{lay.id}/notes",
        data={"note": "판 기본", "process_code": ["OP01"], "text": ["인쇄 색 맞춤"]},
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    page = ok(client, f"/masterdata/layouts/{lay.id}?tab=notes")
    assert "인쇄 색 맞춤" in page and "판 기본" in page
    # 리비전은 비고도 복사
    new = md.revise_item(db, box, "비고 복사 확인")
    assert new.note == "제품 기본"
    assert [n.text for n in md.process_notes(db, new)] == ["탈지 주의\n둘째"]
    assert new.plate is not None and new.plate.id != lay.id
    assert [n.text for n in md.process_notes(db, new.plate)] == ["인쇄 색 맞춤"]


def test_order_copy_edit_and_work_orders(demo: Session) -> None:  # noqa: F811
    db = demo
    box = _box(db)
    md.save_notes(db, box, "제품 기본", [("OP05", "제품 탈지")])
    md.save_notes(db, box.plate, "판 기본", [("OP01", "판 인쇄")])
    o, job = _released(db)
    # 데모 고객 발주는 데모 비고(12/26 데모)를 넣을 때 복사됐다 → 기준정보를 고쳐도 그대로
    plates, _ = order_notes.note_sets(db, o)
    assert plates and all(ns.base not in ("판 기본", "제품 기본") for ns in plates)
    assert any("합판" in ns.base for ns in plates)
    line = _line(o, BOX)
    # 고객 발주에서 고치기
    assert order_notes.save(
        db, o, "plate", job.layout_id, "고객 발주 판 기본", [("OP01", "고객 발주 판 인쇄")]
    )
    assert order_notes.save(db, o, "line", line.id, "", [("OP05", "고객 발주 제품 탈지")])
    assert not order_notes.save(db, o, "line", line.id, "", [("OP05", "고객 발주 제품 탈지")])
    db.expire_all()
    book = NoteBook(db, [job])
    wos = {
        w.process_code: w for w in db.scalars(select(WorkOrder).where(WorkOrder.job_id == job.id))
    }
    print_notes = book.for_wo(job, "OP01")
    assert print_notes[:2] == ["고객 발주 판 기본", "고객 발주 판 인쇄"]
    assert "제품 탈지" not in " ".join(print_notes)  # 기준정보 글이 아니라 고객 발주 복사본
    if "OP05" in wos:
        assert any("고객 발주 제품 탈지" in n for n in book.for_wo(job, "OP05", line.id))

    # 복사 전 고객 발주(지난 고객 발주): 기준정보의 비고를 읽는다
    db.execute(delete(OrderNote).where(OrderNote.order_id == o.id))
    db.flush()
    book = NoteBook(db, [job])
    assert book.for_wo(job, "OP01")[:2] == ["판 기본", "판 인쇄"]
    assert any("제품 탈지" in n for n in book.for_wo(job, "OP05", line.id))
    # 다시 복사하면 지금 기준정보 비고가 들어온다
    assert order_notes.ensure(db, o) > 0
    plates, _ = order_notes.note_sets(db, o)
    assert any(ns.base == "판 기본" for ns in plates)


def test_order_notes_tab(client: TestClient, db: Session) -> None:  # noqa: F811
    assert seed_sales_demo(db)
    from app.domain.sales.models import SalesOrder

    o = db.scalar(select(SalesOrder))
    assert o is not None
    page = ok(client, f"/sales/orders/{o.id}?tab=notes")
    assert "판 비고" in page and "제품 비고" in page and 'hx-post="/sales/orders/' in page
    plates, lines = order_notes.note_sets(db, o)
    p, ln = plates[0], lines[0]
    r = client.post(
        f"/sales/orders/{o.id}/notes",
        data={
            f"{p.prefix}note": "판에 적은 글",
            f"{ln.prefix}note": "",
            f"{ln.prefix}process_code": ["OP01"],
            f"{ln.prefix}text": ["제품 인쇄 글"],
        },
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200 and _toast(r) == "비고를 저장했어요"
    plates, lines = order_notes.note_sets(db, o)
    assert plates[0].base == "판에 적은 글"
    assert [(x.process_code, x.text) for x in lines[0].rows] == [("OP01", "제품 인쇄 글")]
    # 기준정보는 그대로
    assert not db.scalars(select(ProcessNote).where(ProcessNote.text == "제품 인쇄 글")).first()
