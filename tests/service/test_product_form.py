"""완제품 입력 (12/14): 순서·묶음, 원지·원단 선택으로 조합이 정해지고 싸바리는 원지만일 때."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import BusinessError
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item
from app.web.erp.masters.specs import F_GROUPS, item_fields
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db

PAPER, BOARD = "PMNL350", "SK01EF"


def _id(db: Session, code: str) -> int:
    v = db.scalar(select(Item.id).where(Item.code == code))
    assert v is not None
    return v


def _new(db: Session, **picks: object) -> Item:
    cust = db.scalar(select(Item.customer_id).where(Item.category == "F"))
    return md.create_item(
        db, "F", {"name": "선택 시험", "customer_id": cust, **picks}, allow_duplicate=True
    )


@pytest.mark.parametrize(
    ("paper", "board", "ptype", "sheet", "liner", "tag"),
    [
        (True, False, "paper", PAPER, None, "원지"),
        (False, True, "board", BOARD, None, "골판지"),
        (True, True, "paper_board", PAPER, BOARD, "합지"),
        (False, False, None, None, None, None),
    ],
)
def test_material_picks_set_type(
    client: TestClient,  # noqa: F811  데모 기준정보
    db: Session,
    paper: bool,
    board: bool,
    ptype: str | None,
    sheet: str | None,
    liner: str | None,
    tag: str | None,
) -> None:
    item = _new(
        db,
        paper_item_id=_id(db, PAPER) if paper else None,
        board_item_id=_id(db, BOARD) if board else None,
    )
    assert item.production_type == ptype
    assert item.base_sheet_item_id == (_id(db, sheet) if sheet else None)
    assert item.base_liner_item_id == (_id(db, liner) if liner else None)
    assert md.item_tags(item)[:1] == ([tag] if tag else [])
    # 화면에서 다시 읽으면 같은 선택
    assert (item.paper_item_id is not None, item.board_item_id is not None) == (paper, board)


def test_sabari_only_with_paper_only(client: TestClient, db: Session) -> None:  # noqa: F811
    with pytest.raises(BusinessError, match="싸바리는 원지만"):
        _new(db, paper_item_id=_id(db, PAPER), board_item_id=_id(db, BOARD), sabari=True)
    with pytest.raises(BusinessError, match="싸바리는 원지만"):
        _new(db, board_item_id=_id(db, BOARD), sabari=True)
    item = _new(db, paper_item_id=_id(db, PAPER), sabari=True)
    assert md.item_tags(item) == ["원지", "싸바리"]
    # 원단을 더하면 싸바리를 풀어야 한다
    with pytest.raises(BusinessError, match="싸바리는 원지만"):
        md.update_item(db, item, {"board_item_id": _id(db, BOARD)})
    md.update_item(db, item, {"board_item_id": _id(db, BOARD), "sabari": False})
    assert item.production_type == "paper_board"


def test_wrong_material_category(client: TestClient, db: Session) -> None:  # noqa: F811
    with pytest.raises(BusinessError, match="원지 칸에는"):
        _new(db, paper_item_id=_id(db, BOARD))


def test_form_order_and_screen(client: TestClient, db: Session) -> None:  # noqa: F811
    names = [f.name for f in item_fields("F")]
    assert names[:10] == [
        "code",
        "customer_id",
        "procurement",
        "name",
        "paper_item_id",
        "paper_length",
        "paper_width",
        "board_item_id",
        "board_length",
        "board_width",
    ]
    assert names[10] == "sabari" and names[-1] == "note"
    # 판 정보(판 대장에 저장) → 박스 정보 (12/24 판 대장·박스 정보 분리)
    assert [t for t, _ in F_GROUPS] == [
        "기본",
        "원지·원단",
        "칼사이즈",
        "인쇄 정보",
        "코팅·후가공",
        "박스 규격",
        "싸바리 보드",
        "후가공 디자인",
        "포장단위",
        "비고",
    ]
    page = ok(client, "/masterdata/items/new?category=F")
    page = page[page.index('action="/masterdata/items/new"') :]  # 입력 칸만
    order = [
        page.index(t)
        for t in (
            "조달 방식",
            "품목명",
            ">원지<",
            "원지 규격 장",
            "원지 규격 폭",
            ">원단<",
            "원단 규격 장",
            "원단 규격 폭",
            'for="f-sabari"',
            "칼사이즈",
            "인쇄 정보",
            "코팅·후가공",
            ">박스 정보",
            "박스 규격",
            'for="f-board_supply"',
            "후가공 디자인",
            "포장단위",
            ">비고<",
        )
    ]
    assert order == sorted(order)
    assert "원지·원단</label>" not in page  # 조합은 고르지 않는다
    # 상세: 원지+원단 품목은 두 칸에 지금 값이 보인다
    box = db.scalar(select(Item).where(Item.code == "F001050002300"))
    assert box is not None
    assert box.plate is not None  # 합판·확정 판의 판 정보는 판 대장 판 사양 탭에서 고친다 (12/24)
    detail = ok(client, f"/masterdata/layouts/{box.plate.id}?tab=spec")
    assert f'name="paper_item_id" value="{PAPER}"' in detail
    assert f'name="board_item_id" value="{BOARD}"' in detail


def test_paper_and_board_size(client: TestClient, db: Session) -> None:  # noqa: F811
    """원지 밑에 원지 규격, 원단 밑에 원단 규격 (12/20). 합지해도 두 규격은 달라도 된다."""
    paper, board = _id(db, PAPER), _id(db, BOARD)
    p = _new(db, paper_item_id=paper, paper_length=788, paper_width=1091)
    assert p.size == (788, 1091) and (p.paper_length, p.board_length) == (788, None)
    b = _new(db, board_item_id=board, board_length=1100, board_width=1300)
    assert b.size == (1100, 1300) and (b.paper_length, b.board_width) == (None, 1300)
    # 한쪽만 넣으면 다른 쪽은 비어 있다 (같은 값으로 채우지 않는다)
    both = _new(db, paper_item_id=paper, board_item_id=board, paper_length=788, paper_width=1091)
    assert both.paper_size == (788, 1091) and not both.board_size
    with pytest.raises(BusinessError, match="원단 규격 장·폭은 둘 다"):
        md.update_item(db, both, {"board_length": 800})
    rev = both.spec_rev
    md.update_item(db, both, {"board_length": 800, "board_width": 1100}, allow_duplicate=True)
    assert both.paper_size == (788, 1091) and both.board_size == (800, 1100)
    assert both.spec_rev == rev + 1  # 원단 규격도 사양
    # 자재를 빼고 더해도 남은 자재의 규격이 따라간다
    md.update_item(db, both, {"paper_item_id": None}, allow_duplicate=True)
    assert both.production_type == "board" and both.size == (800, 1100) and not both.liner_size
    md.update_item(
        db,
        both,
        {"paper_item_id": paper, "paper_length": 788, "paper_width": 1091},
        allow_duplicate=True,
    )
    assert (both.paper_size, both.board_size) == ((788, 1091), (800, 1100))
    md.update_item(db, both, {"board_item_id": None}, allow_duplicate=True)
    assert both.size == (788, 1091) and not both.liner_size
    md.update_item(
        db,
        both,
        {"board_item_id": board, "board_length": 800, "board_width": 1100},
        allow_duplicate=True,
    )
    # 자재 없이 규격만, 장만 넣기는 안 된다
    with pytest.raises(BusinessError, match="원단을 먼저"):
        md.update_item(db, p, {"board_length": 800, "board_width": 1100})
    with pytest.raises(BusinessError, match="둘 다"):
        md.update_item(db, p, {"paper_width": None})
    page = ok(client, f"/masterdata/items/{both.id}")
    for f, v in (("paper_length", 788), ("board_length", 800), ("board_width", 1100)):
        assert f'name="{f}" value="{v}"' in page
    assert "원단 규격 장" in ok(client, f"/design/blanks/{b.id}")
    blank = ok(client, f"/design/blanks/{both.id}")
    assert "원지 규격 장" in blank and 'name="liner_length"' in blank
    # 칼사이즈 확정 뒤에는 두 규격 모두 읽기 전용
    md.update_item(db, both, {"blank_length": 300, "blank_width": 400}, allow_duplicate=True)
    md.confirm_blank(db, both, {})
    assert {"paper_length", "board_width"} <= md.locked_fields(both)
    with pytest.raises(BusinessError, match="고칠 수 없어요"):
        md.update_item(db, both, {"board_length": 788, "board_width": 1091})


def test_tabs_and_blank_confirm(
    client: TestClient,  # noqa: F811
    db: Session,
) -> None:
    box = db.scalar(select(Item).where(Item.code == "F001050002300"))
    assert box is not None
    basic = ok(client, f"/masterdata/items/{box.id}")
    # 출력 데이터·목형·인쇄 사양은 기본 정보가 아니라 디자인부 탭에 (보기만, 12/14)
    assert 'id="output-data"' not in basic and 'id="print-spec"' not in basic
    assert "원지만 → 원지" in basic  # 품목 묶음 제목 옆 설명
    assert basic.count("디자인 확정 전") == 1  # 인쇄 정보 (디자인실)
    assert basic.count("목형 확정 전") == 1  # 칼사이즈 (목형실)
    assert f'href="/design/blanks/{box.id}"' in basic and f'href="/design/print/{box.id}"' in basic
    design = ok(client, f"/masterdata/items/{box.id}?tab=design")
    for sec in ("blank-spec", "print-spec", "output-data", "item-dies"):
        assert f'id="{sec}"' in design
    assert "<form" not in design.split('id="blank-spec"')[1].split('id="item-dies"')[0]
    assert ok(client, f"/masterdata/items/{box.id}?tab=dies")  # 예전 탭 주소는 기본 정보로

    # 목형실 칼사이즈 확정 화면 (목록은 목형 의뢰로 옮겼다, 12/24)
    r = client.get("/design/blanks", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/sales/requests/die"
    r = client.post(
        f"/design/blanks/{box.id}",
        data={"blank_length": "999", "blank_width": str(box.blank_width or "")},
        follow_redirects=False,
    )
    assert r.status_code >= 400 and box.blank_confirmed_at is None  # 바꾸면 사유 필요

    # 디자인부 칼사이즈 확정: 바꾸면 사유 필요, 확정 뒤 칼사이즈가 바뀌면 다시 확정 전
    with pytest.raises(BusinessError, match="사유"):
        md.confirm_blank(db, box, {"blank_length": 999, "blank_width": box.blank_width})
    md.confirm_blank(db, box, {})
    assert box.blank_confirmed_at is not None
    after = ok(client, f"/masterdata/items/{box.id}")
    assert "목형 확정 전" not in after and ">목형 확정</a>" in after
    rev = box.spec_rev
    md.confirm_blank(db, box, {"blank_length": 510}, reason="접착날개")
    assert box.blank_length == 510 and box.spec_rev == rev + 1
    # 담당 잠금 (12/18): 확정 뒤 영업은 못 고친다 → 변경 요청 → 목형실이 고치거나 확정을 푼다
    with pytest.raises(BusinessError, match="목형실"):
        md.update_item(db, box, {"blank_width": (box.blank_width or 0) + 1}, allow_duplicate=True)
    with pytest.raises(BusinessError, match="목형실"):
        md.update_item(db, box, {"length": (box.length or 0) + 1}, allow_duplicate=True)
    md.update_item(db, box, {"blank_width": box.blank_width}, allow_duplicate=True)  # 그대로는 됨
    page = ok(client, f"/masterdata/items/{box.id}")
    assert "목형실 확정 · 잠김" in page and 'id="change-request"' in page
    r = client.post(
        f"/masterdata/items/{box.id}/change-request",
        data={"group": "blank", "text": "폭 5mm 늘려 주세요"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "폭 5mm 늘려 주세요" in ok(client, f"/design/blanks/{box.id}")
    # 품목 화면 저장은 잠긴 칸을 빼고 저장 (칼사이즈는 그대로)
    md.confirm_blank(db, box, {"length": (box.length or 0) + 1}, reason="박스 규격 변경")
    assert box.blank_confirmed_at is not None
    with pytest.raises(BusinessError, match="사유"):
        md.unconfirm(db, box, "blank", "")
    md.unconfirm(db, box, "blank", "원지 변경은 영업이")
    assert box.blank_confirmed_at is None
    md.update_item(db, box, {"blank_width": (box.blank_width or 0) + 1}, allow_duplicate=True)


def test_coating_multi_and_code_names(client: TestClient, db: Session) -> None:  # noqa: F811
    box = db.scalar(select(Item).where(Item.code == "F001050002300"))
    assert box is not None
    # 코팅도 여러 개 (쉼표로 저장), 라우팅 제안은 코팅마다 한 줄
    md.update_item(db, box, {"coating": "matte, spot_uv"}, allow_duplicate=True)
    assert box.coating == "MATTE, SPOT_UV"
    with pytest.raises(BusinessError, match="코팅 세부 공정에 없는"):
        md.update_item(db, box, {"coating": "MATTE, NOPE"}, allow_duplicate=True)
    steps = [(s.process_code, s.detail) for s in md.suggest_routing(db, box)]
    assert ("OP02", "MATTE") in steps and ("OP02", "SPOT_UV") in steps

    assert box.plate is not None  # 판 정보는 판 대장 판 사양 탭에서 (12/24)
    page = ok(client, f"/masterdata/layouts/{box.plate.id}?tab=spec")
    # 여러 개 선택: 코드 + 이름 체크 칸, 고른 것은 체크
    # 고른 순서 번호가 붙는다 (12/15: 선택 순서 = 라우팅 순서)
    assert '<input type="checkbox" value="SPOT_UV" checked' in page
    assert "<span class=\"pick-no\" x-text=\"order.indexOf('SPOT_UV') + 1 || ''\">2</span>" in page
    assert '<span class="text-code">SPOT_UV</span> 부분 UV' in page
    assert 'name="coating" value="MATTE, SPOT_UV"' in page
    assert '<span class="text-code">GOLD</span> 금박' in page
    # 참조 칸은 이름으로 검색해 고르고, 코드는 숨은 칸으로 간다 (12/15)
    paper = db.scalar(select(Item).where(Item.code == PAPER))
    assert paper is not None
    after = page.split('name="paper_item_id"')[1][:800]
    assert f'value="{PAPER}"' in after and f'value="{paper.name}"' in after


def test_sabari_group_and_board_fields(client: TestClient, db: Session) -> None:  # noqa: F811
    assert dict(F_GROUPS)["싸바리 보드"] == ("board_spec", "board_supply")
    assert "sabari" in dict(F_GROUPS)["원지·원단"]  # 싸바리 여부는 판 정보
    item = _new(db, paper_item_id=_id(db, PAPER), sabari=True, board_spec="2mm 회색 보드")
    assert item.board_supply is not None  # 설정 기본값
    # 싸바리를 끄면 보드 사양·조달도 비운다
    md.update_item(db, item, {"sabari": False}, allow_duplicate=True)
    assert item.board_spec is None and item.board_supply is None
    page = ok(client, f"/masterdata/items/{item.id}")
    assert "보드 사양·조달은 싸바리일 때만 (보드 사양은 선택)" in page
    # 가공 정보: 코팅 줄, 다음 줄 후가공 (칸마다 한 줄 전체)
    i = page.index('name="coating"')
    for name in ("coating", "finishes"):
        j = page.index(f'name="{name}"')
        assert page[page.rfind('<div class="field', 0, j) :].startswith(
            '<div class="field field-wide">'
        )
    assert i < page.index('name="finishes"')


def test_resin_plate_only_for_board(client: TestClient, db: Session) -> None:  # noqa: F811
    board = _new(db, board_item_id=_id(db, BOARD))
    assert board.resin_plate_supply is not None  # 원단만 → 설정 기본값
    paper = _new(db, paper_item_id=_id(db, PAPER), resin_plate_supply="partner")
    assert paper.resin_plate_supply is None  # 원지가 있으면 쓰지 않는다
    md.update_item(db, board, {"paper_item_id": _id(db, PAPER)}, allow_duplicate=True)
    assert board.production_type == "paper_board" and board.resin_plate_supply is None


def test_box_and_blank_size_two_decimals(client: TestClient, db: Session) -> None:  # noqa: F811
    from decimal import Decimal as D

    item = _new(db, paper_item_id=_id(db, PAPER), length="150.5", width=100, height="120.25")
    assert (item.length, item.width, item.height) == (D("150.50"), D("100.00"), D("120.25"))
    with pytest.raises(BusinessError, match="소수 2자리까지"):
        md.update_item(db, item, {"blank_length": "200.125"}, allow_duplicate=True)
    md.update_item(db, item, {"blank_length": "200.12", "blank_width": 300}, allow_duplicate=True)
    md.confirm_blank(db, item, {})
    rev = item.spec_rev
    # 같은 값을 다시 저장해도(150.5 = 150.50) 사양 변경·확정 해제가 아니다
    md.update_item(db, item, {"length": "150.50", "blank_width": "300"}, allow_duplicate=True)
    assert item.spec_rev == rev and item.blank_confirmed_at is not None
    page = ok(client, f"/masterdata/items/{item.id}")
    # 칼사이즈 확정 뒤라 박스 규격은 읽기 전용 (12/18 담당 잠금)
    assert 'id="f-length" class="input" value="150.5" disabled' in page
    assert 'id="f-width" class="input" value="100" disabled' in page
    assert "지금 200.12 × 300 mm" in ok(client, f"/design/blanks/{item.id}")
    assert "200.12 × 300 mm" in ok(client, f"/masterdata/items/{item.id}?tab=design")


def test_component_same_form(client: TestClient, db: Session) -> None:  # noqa: F811
    """구성품도 완제품과 같은 묶음·원지·원단 선택 (12/14). 조달은 구매·제조·혼용, 판매 가능."""
    from app.web.erp.masters.specs import I_GROUPS

    assert [t for t, _ in I_GROUPS] == [t for t, _ in F_GROUPS]
    assert dict(I_GROUPS)["기본"] == ("code", "customer_id", "procurement", "sellable", "name")
    page = ok(client, "/masterdata/items/new?category=I")
    page = page[page.index('action="/masterdata/items/new"') :]
    for t in (
        ">원지·원단</h3>",
        ">싸바리 보드</h3>",
        ">코팅·후가공</h3>",
        "원지만 → 원지",
        "판매 가능",
    ):
        assert t in page
    assert 'name="paper_item_id"' in page and "원지·원단</label>" not in page
    assert ">혼용<" in page  # 구성품 조달 선택지
    cust = db.scalar(select(Item.customer_id).where(Item.category == "F"))
    insert = md.create_item(
        db,
        "I",
        {
            "name": "속지 시험",
            "customer_id": cust,
            "procurement": "make",
            "paper_item_id": _id(db, PAPER),
            "board_item_id": _id(db, BOARD),
        },
        allow_duplicate=True,
    )
    assert insert.production_type == "paper_board"
    detail = ok(client, f"/masterdata/items/{insert.id}")
    assert f'name="board_item_id" value="{BOARD}"' in detail and "디자인 확정 전" in detail


def test_new_item_button_follows_category(client: TestClient) -> None:  # noqa: F811
    page = ok(client, "/masterdata/items?category=P")
    assert 'id="new-item" class="btn btn-primary" href="/masterdata/items/new?category=P"' in page
    # 분류는 하위 메뉴로 고른다 (12/17): 화면 안 분류 버튼 없음, 검색해도 분류 유지
    assert 'type="radio" name="category"' not in page
    assert '<input type="hidden" name="category" value="P">' in page
    for c, title in (("S", "원단 등록"), ("R", "부자재 등록"), ("A", "부속품 등록")):
        assert title in ok(client, f"/masterdata/items/new?category={c}")


def _form_data(html: str, action: str) -> dict[str, str]:
    """화면의 폼 값을 브라우저처럼 모은다 (입력·선택·체크·글상자)."""
    from html.parser import HTMLParser

    out: dict[str, str] = {}

    class P(HTMLParser):
        inside = False
        select: str | None = None
        textarea: str | None = None

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            a = {k: v or "" for k, v in attrs}
            if tag == "form":
                self.inside = a.get("action") == action
            if not self.inside:
                return
            name = a.get("name")
            if tag == "input" and name:
                kind = a.get("type", "text")
                if kind in ("checkbox", "radio"):
                    if "checked" in a:
                        out[name] = a.get("value") or "on"
                else:
                    out[name] = a.get("value", "")
            elif tag == "select" and name:
                self.select = name
                out.setdefault(name, "")
            elif tag == "option" and self.select and "selected" in a:
                out[self.select] = a.get("value", "")
            elif tag == "textarea" and name:
                self.textarea = name
                out[name] = ""

        def handle_endtag(self, tag: str) -> None:
            if tag == "form":
                self.inside = False
            elif tag == "select":
                self.select = None
            elif tag == "textarea":
                self.textarea = None

        def handle_data(self, data: str) -> None:
            if self.textarea:
                out[self.textarea] += data

    P().feed(html)
    return out


def test_copy_item_with_components_and_routing(client: TestClient, db: Session) -> None:  # noqa: F811
    """품목 복사 (12/15): 고른 품목 칸을 채운 등록 화면 → 새 코드, 구성품·공정도 복사."""
    src = db.scalar(select(Item).where(Item.code == "F001050002300"))
    assert src is not None
    detail = ok(client, f"/masterdata/items/{src.id}")
    assert f"/masterdata/items/new?category=F&amp;copy={src.code}" in detail
    page = ok(client, f"/masterdata/items/new?category=F&copy={src.code} {src.name}")
    assert f"{src.code} {src.name}</strong>을(를) 복사했어요" in page
    data = _form_data(page, "/masterdata/items/new")
    assert data["copy_from"] == str(src.id) and data["name"] == src.name
    # 이름 그대로면 비슷한 품목 경고: 화면이 다시 그려지는 422 (409면 화면에 안 보인다)
    r = client.post("/masterdata/items/new", data=data, follow_redirects=False)
    assert r.status_code == 422 and "비슷한 품목" in r.text and 'name="copy_from"' in r.text
    r = client.post(
        "/masterdata/items/new", data={**data, "allow_duplicate": "on"}, follow_redirects=False
    )
    assert r.status_code == 303, r.text[:500]
    new = db.scalar(select(Item).where(Item.name == src.name, Item.id != src.id))
    assert new is not None and new.code != src.code and new.customer_id == src.customer_id
    assert new.paper_item_id == src.paper_item_id and new.board_item_id == src.board_item_id

    def kids(i: Item) -> list[tuple]:
        return [(c.child_item_id, c.qty) for c in md.components(db, i.id)]

    def steps(i: Item) -> list[tuple]:
        return [
            (ln.seq, ln.process_code, ln.process_detail_id) for ln in md.routing_lines(db, i.id)
        ]

    assert kids(new) == kids(src) and steps(new) == steps(src)


def test_pack_unit_and_base_pallet(client: TestClient, db: Session) -> None:  # noqa: F811
    """포장단위 (12/25): 박스당 N개 · 파렛트당 N박스 한 줄, 기준 파렛트는 기준정보 파렛트에서."""
    from app.domain.masterdata.models import PalletType
    from app.domain.mes import packing

    pt = PalletType(code="T-BASE", name="기준 시험 파렛트", kind="KCC", length=1100, width=1100)
    db.add(pt)
    db.flush()
    page = ok(client, "/masterdata/items/new?category=F")
    page = page[page.index('action="/masterdata/items/new"') :]
    assert ">포장단위</h3>" in page and "결속단위" not in page
    # 한 줄: 박스당 [ ]개 · 파렛트당 [ ]박스, 도수·별색도 면마다 한 줄
    row = page[page.index('for="f-bundle_qty"') :][:1500]
    assert row.index("박스당") < row.index('name="bundle_qty"') < row.index("파렛트당")
    assert row.index('name="pallet_bundles"') < row.index(">박스<")
    assert "앞면 도수·별색" in page and "뒷면 도수·별색" in page
    assert "기준 시험 파렛트" in page  # 기준 파렛트 고르기 목록
    data = _form_data(page, "/masterdata/items/new")
    cust = db.scalar(select(Item).where(Item.category == "F"))
    assert cust is not None and cust.customer is not None
    data |= {
        "name": "포장단위 시험",
        "customer_id": cust.customer.code,
        "bundle_qty": "50",
        "pallet_bundles": "40",
        "base_pallet_id": "T-BASE",
        "allow_duplicate": "on",
    }
    r = client.post("/masterdata/items/new", data=data, follow_redirects=False)
    assert r.status_code == 303, r.text[:500]
    item = db.scalar(select(Item).where(Item.name == "포장단위 시험"))
    assert item is not None
    assert (item.bundle_qty, item.pallet_bundles, item.base_pallet_id) == (50, 40, pt.id)
    # 포장 정보 기본값: 박스 입수·파렛트당 박스 수·기준 파렛트
    assert packing.defaults(item) == (50, 40, pt.id)
