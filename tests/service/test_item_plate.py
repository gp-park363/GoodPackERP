"""품목 화면 판 카드 (12/24 판 대장 2단계): 판 정보 / 박스 정보로 나눠 보고,
등록 때 판을 먼저 고른다 (새 독판 기본 / 판 대장의 판에 앉히기).
판 정보는 독판·작성 중일 때만 품목 화면에서 고친다."""

import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core.errors import BusinessError
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Customer, Item
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db
BOX, PAPER = "F001050002300", "PMNL350"


def _item(db: Session, code: str) -> Item:
    it = db.scalar(select(Item).where(Item.code == code))
    assert it is not None
    return it


def _solo(db: Session, name: str = "독판 시험") -> Item:
    box = _item(db, BOX)
    return md.create_item(
        db,
        "F",
        {
            "name": name,
            "customer_id": box.customer_id,
            "paper_item_id": _item(db, PAPER).id,
            "paper_length": 788,
            "paper_width": 1091,
            "length": 100,
            "width": 80,
            "height": 40,
        },
        allow_duplicate=True,
    )


def test_new_form_plate_first(client: TestClient, db: Session) -> None:  # noqa: F811
    page = ok(client, "/masterdata/items/new?category=F")
    form = page[page.index('action="/masterdata/items/new"') :]
    assert 'name="plate_mode" value="new"' in form and 'value="existing"' in form
    assert form.index('name="plate_mode"') < form.index(">판 정보") < form.index(">박스 정보")
    plate = _item(db, BOX).plate
    assert plate is not None and plate.code in form  # 판 대장의 판 고르기


def test_create_on_existing_plate(client: TestClient, db: Session) -> None:  # noqa: F811
    box = _item(db, BOX)
    lay = box.plate
    assert lay is not None
    cust = db.get(Customer, box.customer_id)
    assert cust is not None
    r = client.post(
        "/masterdata/items/new",
        data={
            "category": "F",
            "customer_id": cust.code,
            "name": "같은 판 새 제품",
            "procurement": "make",
            "plate_mode": "existing",
            "plate_code": lay.code,
            "plate_up": "2",
            "paper_item_id": "",  # 판 정보 칸이 와도 판 것을 쓴다
            "length": "120",
            "width": "80",
            "height": "40",
            "allow_duplicate": "on",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303, re.findall(r"(?:notice[^>]*>|field-error\">)([^<]+)", r.text)
    new = db.scalar(select(Item).where(Item.name == "같은 판 새 제품"))
    assert new is not None and new.base_layout_id == lay.id
    assert any(ll.item_id == new.id and ll.up == 2 for ll in lay.lines)
    assert new.base_sheet_item_id == lay.sheet_item_id  # 판 사양은 그 판 것
    # 없는 판 → 판 칸 오류
    r = client.post(
        "/masterdata/items/new",
        data={
            "category": "F",
            "customer_id": cust.code,
            "name": "없는 판",
            "plate_mode": "existing",
            "plate_code": "L-NOPE",
        },
    )
    assert r.status_code == 422 and "판 대장에서 골라" in r.text


def test_detail_plate_card_and_lock(client: TestClient, db: Session) -> None:  # noqa: F811
    box = _item(db, BOX)
    lay = box.plate
    assert lay is not None
    page = ok(client, f"/masterdata/items/{box.id}")
    assert 'id="plate-card"' in page and lay.code in page and "판 열기" in page
    assert "판 대장</a>에서 고쳐요" in page  # 확정·합판 판
    sheet_before = lay.sheet_item_id
    r = client.post(
        f"/masterdata/items/{box.id}",
        data={"name": box.name, "paper_item_id": "", "board_item_id": "", "note": "메모"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and lay.sheet_item_id == sheet_before  # 판 정보는 안 바뀐다

    solo = _solo(db)
    page = ok(client, f"/masterdata/items/{solo.id}")
    assert "여기서도 고쳐요" in page


def test_change_base_plate(client: TestClient, db: Session) -> None:  # noqa: F811
    solo = _solo(db)
    old = solo.plate
    target = _solo(db, "같은 원지 독판").plate  # 같은 유형·원지끼리 합판
    assert old is not None and target is not None
    page = ok(client, f"/masterdata/items/{solo.id}")
    assert "기준 판 바꾸기" in page and target.code in page
    r = client.post(
        f"/masterdata/items/{solo.id}/plate",
        data={"plate_code": target.code, "up": "1"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and solo.base_layout_id == target.id
    assert old.status == "stopped"  # 이 제품만 쓰던 작성 중 독판은 중지
    with pytest.raises(BusinessError, match="조는 1 이상"):
        md.seat_on_plate(db, _solo(db, "세 번째"), target, 0)
