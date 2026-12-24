"""판 구성: 품목 먼저 고르기 (12/14).

같은 고객·같은 원지·원단끼리만, 유형은 앉힌 품목 수로 독판·합판 (12/21),
구성품은 기본으로 따라 들어오고,
시트·합지 원단의 장·폭은 제품 규격이 기본. 만든 뒤에도 고칠 수 있다.
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import BusinessError
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item, Layout, RoutingLine
from tests.service.test_die import BOX, INSERT, _item, demo  # noqa: F401
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처


def _product(db: Session, box: Item, name: str, **materials: int | None) -> Item:
    return md.create_item(
        db,
        "F",
        {
            "customer_id": box.customer_id,
            "name": name,
            "procurement": "make",
            "blank_length": 300,
            "blank_width": 400,
            **materials,
        },
        allow_duplicate=True,
    )


def test_create_from_items_rules(demo: Session) -> None:  # noqa: F811
    box, insert = _item(demo, BOX), _item(demo, INSERT)
    cid = box.customer_id
    assert cid is not None
    paper = demo.get(Item, box.base_sheet_item_id)
    board = demo.get(Item, box.base_liner_item_id)
    assert paper is not None and board is not None
    # 판 먼저 구조 (12/24): 데모는 박스·속지가 한 판을 쓴다. 규격 규칙을 보려고 속지 판을 따로 둔다
    md.new_plate(demo, insert, copy_from=insert.plate)
    box.sheet_length, box.sheet_width = 900, 1200  # 속지는 788×1091: 규격이 달라 판 구성 따로
    off = md.create_layout_from_items(demo, cid, [(box.id, 1)])
    assert [ln.item_id for ln in off.lines] == [box.id] and off.size == (900, 1200)
    insert.sheet_length, insert.sheet_width = 900, 1200
    # 원지 규격이 같아도 원단 규격이 다르면 판 구성 따로, 원단 규격은 원지와 달라도 된다 (12/20)
    box.liner_length, box.liner_width = 950, 1250
    off = md.create_layout_from_items(demo, cid, [(box.id, 1)])
    assert [ln.item_id for ln in off.lines] == [box.id]
    assert off.size == (900, 1200) and off.liner_size == (950, 1250)
    with pytest.raises(BusinessError, match="원단 규격"):
        md.add_layout_line(demo, off, insert.id, 2)
    insert.liner_length, insert.liner_width = 950, 1250
    with pytest.raises(BusinessError, match="합지 원단의 장·폭"):
        md.update_layout(demo, off, {"liner_length": None, "liner_width": None})
    md.update_layout(demo, off, {"liner_length": 400, "liner_width": 500})
    assert any("합지 원단 면적보다" in w for w in md.layout_warnings(demo, off))
    assert md.layout_changes(off) == ["합지 원단 950×1250 → 400×500 mm"]

    # 독판 + 구성품 기본: 박스 2조 → 속지(2장) 4조가 따라 들어온다, 시트는 제품 재단 규격
    lay = md.create_layout_from_items(demo, cid, [(box.id, 2)])
    assert lay.layout_type == "mixed" and lay.name == f"{box.name}-구성"  # 박스 + 속지 = 합판
    assert {ln.item_id: ln.up for ln in lay.lines} == {box.id: 2, insert.id: 4}
    assert (lay.sheet_item_id, lay.liner_item_id) == (paper.id, board.id)
    assert (lay.sheet_length, lay.sheet_width) == (900, 1200)

    # 구성품 빼기, 시트 직접 넣기
    lay2 = md.create_layout_from_items(
        demo,
        cid,
        [(box.id, 1)],
        include_components=False,
        sheet_length=800,
        sheet_width=1100,
    )
    assert [ln.item_id for ln in lay2.lines] == [box.id]
    assert (lay2.sheet_length, lay2.sheet_width) == (800, 1100)
    assert any("속지" in w or INSERT in w for w in md.layout_warnings(demo, lay2))

    # 같은 유형·원지·원단·공정 제품끼리 합판
    twin = _product(
        demo,
        box,
        "같은 판 박스",
        paper_item_id=paper.id,
        board_item_id=board.id,
        sheet_length=900,
        sheet_width=1200,
        liner_length=950,
        liner_width=1250,
    )
    with pytest.raises(BusinessError, match="공정이 달라"):  # 코팅·후가공·조립이 다르다
        md.create_layout_from_items(
            demo, cid, [(box.id, 1), (twin.id, 1)], include_components=False
        )
    md.clear_routing(demo, twin)  # 저장 때 만든 기본 라우팅 대신 박스와 같게
    for ln in md.routing_lines(demo, box.id)[:8]:  # 탈지까지만 같게 (뒤 접착·조립·포장은 없음)
        demo.add(
            RoutingLine(
                item_id=twin.id,
                seq=ln.seq,
                process_code=ln.process_code,
                process_detail_id=ln.process_detail_id,
            )
        )
    demo.flush()
    assert md.process_key(demo, twin) == md.process_key(demo, box)
    box_steps = md.process_key(demo, box)
    assert box_steps is not None and box_steps[-1] == ("OP06", None)  # 탈지까지 비교
    mixed = md.create_layout_from_items(
        demo, cid, [(box.id, 1), (twin.id, 1)], include_components=False
    )
    assert mixed.layout_type == "mixed" and mixed.name.endswith(" 외 1개-구성")

    # 같은 박스만 여러 조면 독판 (12/21), 다른 품목을 더하면 합판이 된다
    solo = md.create_layout_from_items(demo, cid, [(box.id, 4)], include_components=False)
    assert solo.layout_type == "single" and solo.total_up == 4
    md.add_layout_line(demo, solo, twin.id, 1)
    assert solo.layout_type == "mixed"
    # 생산 유형이 다르면 못 한다 (원지만 ↔ 원지+원단)
    other = _product(demo, box, "원지만 박스", paper_item_id=paper.id)
    with pytest.raises(BusinessError, match="원지만이라 원지\\+원단 제품과"):
        md.create_layout_from_items(demo, cid, [(box.id, 1), (other.id, 1)])
    with pytest.raises(BusinessError, match="원지·원단이 이 판 구성과 달라요"):
        md.add_layout_line(demo, lay, other.id, 1)
    # 만든 뒤 품목 더하기도 같은 규칙: 같은 판 박스는 되고, 공정이 다르면 안 된다
    md.add_layout_line(demo, lay2, twin.id, 1)
    plain = _product(demo, box, "무코팅 박스", paper_item_id=paper.id, board_item_id=board.id)
    with pytest.raises(BusinessError, match="공정이 달라"):
        md.add_layout_line(demo, lay2, plain.id, 1)
    # 품목을 먼저 골라야 한다
    with pytest.raises(BusinessError, match="골라 주세요"):
        md.create_layout_from_items(demo, cid, [])

    # 묶음: 같은 원지·원단끼리
    groups = md.layout_candidates(demo, cid)
    same = next(g for g in groups if box in g.items)
    assert twin in same.items and insert in same.items and plain not in same.items
    assert same.ready and same.type_label == "원지+원단" and "코팅" in same.process
    assert other not in same.items

    # 같은 판 구성품도 같은 기준: 공정(탈지까지)이 다르면 따라 들어오지 않고 경고
    coat = next(ln for ln in md.routing_lines(demo, insert.id) if ln.process_code == "OP02")
    md.delete_routing_line(demo, coat)
    lay3 = md.create_layout_from_items(demo, cid, [(box.id, 1)])
    assert [ln.item_id for ln in lay3.lines] == [box.id]
    assert any("판 구성을 따로" in w for w in md.layout_warnings(demo, lay3))
    with pytest.raises(BusinessError, match="공정이 달라"):
        md.add_layout_line(demo, lay3, insert.id, 2)


def test_new_layout_screen(client: TestClient, demo: Session) -> None:  # noqa: F811
    box = _item(demo, BOX)
    assert box.customer is not None
    cust = box.customer.code
    page = ok(client, "/masterdata/layouts/new")
    assert "품목 보기" in page and 'id="layout-items"' not in page
    page = ok(client, f"/masterdata/layouts/new?customer={cust}")
    assert 'id="layout-items"' in page and f'value="{box.id}"' in page and "독판" in page
    # Alpine은 빈 문자열('')도 disabled로 켠다: 아무 묶음도 안 골랐을 때 잠기면 안 된다
    assert ':disabled="!!group &amp;&amp; group !==' in page

    r = client.post(
        "/masterdata/layouts/new",
        data={"customer": cust, "include_components": "on"},
    )
    assert r.status_code == 422 and "앉힐 품목을 골라 주세요" in r.text and "checked" in r.text

    r = client.post(
        "/masterdata/layouts/new",
        data={
            "customer": cust,
            "include_components": "on",
            "item": str(box.id),
            f"up_{box.id}": "2",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    lay = demo.scalars(select(Layout).order_by(Layout.id.desc())).first()
    assert lay is not None and len(lay.lines) == 2
    # 만든 뒤 고치기
    detail = ok(client, f"/masterdata/layouts/{lay.id}")
    assert lay.code in detail and "합판 6조 (2 + 4)" in detail
    md.update_layout(demo, lay, {"name": "고친 이름", "sheet_length": 700})
    assert lay.name == "고친 이름" and lay.sheet_length == 700
