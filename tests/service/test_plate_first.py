"""판 먼저 구조 2단계 화면 (12/24): 판 화면에서 판 사양을 고치면 같은 판 제품이 함께 바뀐다.
확정한 판의 원지·원단은 새 버전으로, 새 버전은 제품의 기준 판이 된다."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core.errors import BusinessError
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item, Layout
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db
BOX, INSERT = "F001050002300", "I001050005100"


def _item(db: Session, code: str) -> Item:
    it = db.scalar(select(Item).where(Item.code == code))
    assert it is not None
    return it


def test_plate_spec_on_layout_page_changes_every_product(
    client: TestClient,  # noqa: F811
    db: Session,
) -> None:
    box, insert = _item(db, BOX), _item(db, INSERT)
    lay = box.plate
    assert lay is not None and insert.plate is lay  # 데모: 박스·속지가 한 판
    page = ok(client, f"/masterdata/layouts/{lay.id}")
    assert 'id="plate-spec"' in page and f"/masterdata/layouts/{lay.id}/spec" in page
    assert box.name in page and insert.name in page
    assert "판 공정 (분할 전)" in ok(client, f"/masterdata/layouts/{lay.id}?tab=routing")
    rev0 = (box.spec_rev, insert.spec_rev)
    data = {
        "paper_item_id": "",
        "board_item_id": "",
        "print_method": box.print_method or "offset",
        "front_colors": str((box.front_colors or 0) + 1),
        "back_colors": str(box.back_colors or 0),
    }
    # 원지·원단 칸은 지금 값 그대로 (화면이 보낸 값)
    for f in ("paper_item_id", "board_item_id"):
        sheet = db.get(Item, getattr(box, f))
        data[f] = sheet.code if sheet else ""
    for f in ("paper_length", "paper_width", "board_length", "board_width"):
        v = getattr(box, f)
        data[f] = str(v) if v is not None else ""
    r = client.post(f"/masterdata/layouts/{lay.id}/spec", data=data, follow_redirects=False)
    assert r.status_code == 303, r.text[:500]
    db.refresh(lay)
    assert box.front_colors == insert.front_colors == lay.front_colors
    assert box.spec_rev > rev0[0] and insert.spec_rev > rev0[1]  # 두 제품 모두 사양 차수 +1


def test_confirmed_plate_material_needs_new_version(db: Session) -> None:
    from app.domain.masterdata.demo import seed_demo

    seed_demo(db)
    box = _item(db, BOX)
    lay = box.plate
    assert lay is not None
    if lay.status == "draft":
        md.confirm_layout(db, lay)
    assert box.base_liner_item_id is not None  # 데모 박스는 합지 (원지 + 원단)
    change = {"base_liner_item_id": None, "liner_length": None, "liner_width": None}
    with pytest.raises(BusinessError, match="바로 바꿀 수 없어요"):
        md.update_item(db, box, change, allow_duplicate=True, owner="blank")
    new = md.new_layout_version(db, lay)
    assert box.base_layout_id == new.id  # 제품은 새 버전을 기준 판으로
    assert new.print_confirmed_at == lay.print_confirmed_at  # 인쇄 사양 확정은 이어받는다
    md.update_item(
        db, box, change, allow_duplicate=True, owner="blank"
    )  # 작성 중 새 버전에서는 고친다
    assert new.liner_item_id is None and lay.liner_item_id is not None
    assert db.get(Layout, lay.id) is lay


def test_quote_step2_groups_lines_by_plate(
    client: TestClient,  # noqa: F811
    db: Session,
) -> None:
    from app.domain.sales import service as sales
    from app.domain.sales.demo import seed_sales_demo

    seed_sales_demo(db)
    box, insert = _item(db, BOX), _item(db, INSERT)
    q = sales.create_quote(db, {"customer_id": box.customer_id})
    sales.add_quote_line(db, q, box.id, tiers="1000")
    sales.add_quote_line(db, q, insert.id, tiers="1000")
    ((plate, lines),) = sales.quote_plates(q)  # 데모: 한 판에 박스·속지
    assert plate is not None and plate is box.plate and len(lines) == 2
    page = ok(client, f"/sales/quotes/{q.id}?step=2")
    assert f"/masterdata/layouts/{plate.id}?tab=spec" in page and "판 공정" in page
    assert page.count('plate-card"') == 1
    # 확정 판은 보기만: 조 입력 대신 [이 견적에서 새 판]
    assert "판 사양 보기" in page and "이 견적에서 새 판" in page and 'name="up-' not in page


def test_design_queues_one_row_per_plate(db: Session) -> None:
    from app.domain.masterdata.demo import seed_demo
    from app.domain.sales import design_dept

    seed_demo(db)
    box, insert = _item(db, BOX), _item(db, INSERT)
    rows = [r for r in design_dept.blank_queue(db, show_all=True) if r.layout is box.plate]
    assert len(rows) == 1 and {it.id for it in rows[0].items} == {box.id, insert.id}


def test_demo_reseeds_products_after_clear(db: Session) -> None:
    """reset-sales --products 뒤 seed-demo: 고객·단가는 두고 제품·판을 새 구조로 다시 넣는다."""
    from app.domain.masterdata.demo import seed_demo
    from app.domain.masterdata.models import ProcessRate
    from app.domain.reset import clear_products

    seed_demo(db)
    rates = db.scalars(select(ProcessRate.id)).all()
    clear_products(db)
    db.flush()
    assert seed_demo(db)
    box = _item(db, BOX)
    assert box.plate is not None and box.plate is _item(db, INSERT).plate
    assert len(db.scalars(select(ProcessRate.id)).all()) == len(rates)  # 단가는 그대로
    assert seed_demo(db) == []  # 두 번은 넣지 않는다


def test_item_routing_tab_splits_plate_and_item(client: TestClient, db: Session) -> None:  # noqa: F811
    """완제품 공정 탭 (12/26): 판 공정(분할 전, 같은 판 제품이 함께 씀)과 품목 공정(분할 뒤)을
    나눠 보이고 둘 다 여기서 고친다. 공정 추가는 판 공정/품목 공정으로 묶어 고른다.
    표준 공정 적용은 없앴다."""
    box = _item(db, BOX)
    lay = box.plate
    assert lay is not None
    plate_lines = md.plate_routing_lines(db, lay.id)
    item_lines = md.item_routing_lines(db, box.id)
    assert plate_lines and item_lines
    page = ok(client, f"/masterdata/items/{box.id}?tab=routing")
    assert 'id="plate-routing"' in page and "품목 공정" in page and "잠김" not in page
    assert "표준 공정 적용" not in page and "/routing/template" not in page
    for ln in plate_lines + item_lines:  # 판 공정도 품목 공정도 그리드에서 고친다
        assert f'data-batch-row="/masterdata/items/{box.id}/routing/{ln.id}"' in page
    plate_part = page[page.index('id="plate-routing"') : page.index("품목 공정 <span")]
    assert all(f"/routing/{ln.id}" in plate_part for ln in plate_lines)
    assert not any(f"/routing/{ln.id}" in plate_part for ln in item_lines)
    add = page[page.index('form="rt-add" name="process_code"') :]
    add = add[: add.index("</select>")]
    assert 'optgroup label="판 공정 (분할 전)"' in add and 'optgroup label="품목 공정' in add
    pre, post = add.split('optgroup label="품목 공정')
    assert "OP00" in pre and "OP07" not in pre and "OP07" in post and "OP00" not in post
    lay_page = ok(client, f"/masterdata/layouts/{lay.id}?tab=routing")
    reps = md.plate_users(db, lay.id)  # 판 화면 → 같은 판 첫 제품의 공정 화면
    assert f"/masterdata/items/{reps[0].id}?tab=routing" in lay_page and "판 공정」에서" in lay_page
    r = client.post(f"/masterdata/items/{box.id}/routing/template", data={"template": "X"})
    assert r.status_code in (404, 405, 422)  # 줄 번호 자리라 숫자가 아니면 422
