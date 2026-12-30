"""판 대장 4단계 (12/25): 고객 발주 품목 탭 판마다 묶어 보기, 실주·만료 견적의 견적 판 정리,
엑셀 판 시트·제품 시트의 판 코드."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core import clock, numbering
from app.domain.masterdata.models import Customer, Item, Layout
from app.domain.sales import service as sales
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Quote
from app.web.erp.masters.excel import Row, run_import
from app.web.erp.masters.specs import SPECS
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처
from tests.service.test_quote_items import _quote_item

pytestmark = pytest.mark.db
BOX = "F001050002300"


def _item(db: Session, code: str) -> Item:
    it = db.scalar(select(Item).where(Item.code == code))
    assert it is not None
    return it


def _quote(db: Session) -> Quote:
    assert seed_sales_demo(db)
    return sales.create_quote(db, {"customer_id": _item(db, BOX).customer_id})


def test_order_lines_grouped_by_plate(client: TestClient, db: Session) -> None:  # noqa: F811
    """고객 발주 품목 탭: 판마다 머리 줄(판 이름 (코드)·독판/합판·사양 요약) 아래 라인."""
    q = _quote(db)
    box = _item(db, BOX)
    a = sales.add_quote_line(db, q, box.id, tiers="1000")
    o = sales.quote_to_order(db, q, {a.id: a.tiers[0].id})  # 속지는 구성품 라인으로 따라온다
    plate = box.plate
    assert plate is not None
    page = ok(client, f"/sales/orders/{o.id}?tab=lines")
    assert page.count('class="row-group"') == 1
    group = page[page.index('class="row-group"') :]
    assert plate.name in group[:2000] and plate.code in group[:2000] and "판 공정" in group[:2000]
    assert "위 판" in page


def test_lost_quote_stops_plates_and_reopen_revives(
    client: TestClient,  # noqa: F811
    db: Session,
) -> None:
    """실주면 이 견적의 견적 판을 중지, 다시 작성하면 되살린다. 다른 견적이 쓰는 판은 둔다."""
    q = _quote(db)
    main = _quote_item(client, db, q, copy=BOX)
    lay = main.plate
    assert lay is not None and lay.quote_id == q.id
    copied = sales.load_plate(db, q, _item(db, BOX).plate)  # type: ignore[arg-type]
    shared = sales.copy_plate_for_quote(db, q, copied[0].layout)  # type: ignore[arg-type]
    other = sales.create_quote(db, {"customer_id": q.customer_id})
    sales.add_quote_line(db, other, _item(db, BOX).id, shared.id)  # 다른 견적도 이 판을 쓴다
    sales.transition_quote(db, q, "lost", "타사 선정", lost_kind="price")
    assert lay.status == "stopped" and shared.status == "draft"
    sales.transition_quote(db, q, "reopen")
    assert lay.status == "draft"


def test_expired_quote_plates_stop_after_days(
    client: TestClient,  # noqa: F811
    db: Session,
) -> None:
    """유효 기한 + 설정 날수(기본 30일)가 지나면 견적 판 중지,
    고치거나 고객 발주로 바꾸면 되살린다."""
    q = _quote(db)
    main = _quote_item(client, db, q, copy=BOX)
    lay = main.plate
    assert lay is not None
    q.valid_until = clock.today() - timedelta(days=10)
    db.flush()
    assert sales.stop_expired_quote_plates(db) == 0  # 아직 30일 안
    assert sales.stop_expired_quote_plates(db, clock.today() + timedelta(days=30)) == 1
    assert lay.status == "stopped"
    q.valid_until = clock.today() + timedelta(days=30)
    sales.update_quote(db, q, {"valid_until": q.valid_until})
    assert lay.status == "draft"


def test_excel_plate_sheet_and_product_plate_code(
    client: TestClient,  # noqa: F811
    db: Session,
) -> None:
    """판 시트로 판을 만들고(코드 비우면 새로, 미리 매긴 코드도), 제품 시트의 판 코드로 앉힌다."""
    assert seed_sales_demo(db)
    box = _item(db, BOX)
    cust = db.get(Customer, box.customer_id)
    paper = db.get(Item, box.base_sheet_item_id)
    assert cust is not None and paper is not None
    base = {"customer_id": cust.code, "paper_item_id": paper.code}
    rows = [
        Row(2, {**base, "name": "엑셀 합판", "paper_length": 788, "paper_width": 1091}, []),
        Row(
            3,
            {
                **base,
                "code": f"L{cust.code}900101",
                "name": "이관 판",
                "paper_length": 640,
                "paper_width": 900,
            },
            [],
        ),
        Row(4, {"customer_id": cust.code, "name": "원지 없음"}, []),
    ]
    res = run_import(db, SPECS["plates"], rows, {})
    assert [r.action for r in res] == ["create", "create", None]
    assert res[2].error and "원지나 원단" in res[2].error
    new = db.scalar(select(Layout).where(Layout.code == res[0].code))
    moved = db.scalar(select(Layout).where(Layout.code == f"L{cust.code}900101"))
    assert new is not None and moved is not None
    assert new.code.startswith(f"L{cust.code}") and new.status == "draft"
    assert new.sheet_item_id == paper.id and new.production_type == "paper"
    assert (new.sheet_length, new.sheet_width) == (788, 1091)
    assert moved.serial == 9001 and moved.sheet_length == 640
    code, _ = numbering.allocate(db, "layout", customer=cust.code, ver=1)
    assert int(code[6:10]) > 9001  # 다음 자동 일련은 이관 코드 뒤
    # 고치기: 빈 칸은 그대로
    res = run_import(
        db,
        SPECS["plates"],
        [Row(2, {"code": new.code, "name": "엑셀 합판 2", "coating": None}, [])],
        {},
    )
    assert res[0].action == "update" and new.name == "엑셀 합판 2" and new.sheet_length == 788
    # 코드 없이 같은 고객·같은 판 이름이면 그 판을 고친다 (수집 템플릿은 이름으로)
    res = run_import(
        db,
        SPECS["plates"],
        [Row(2, {**base, "name": "엑셀 합판 2", "note": "이름으로 찾음"}, [])],
        {},
    )
    assert res[0].action == "update" and res[0].code == new.code and new.note == "이름으로 찾음"
    # 제품 시트: 판 코드나 판 이름을 넣으면 그 판에 앉는다 (판 칸은 쓰지 않음)
    prod = {"customer_id": cust.code, "length": 100, "width": 80, "height": 40}
    rows = [
        Row(2, {**prod, "name": "엑셀 박스 가", "plate_code": new.code, "plate_up": 2}, []),
        Row(
            3,
            {
                **prod,
                "name": "엑셀 박스 나",
                "plate_code": new.code,
                "paper_item_id": paper.code,
                "paper_length": 500,
                "paper_width": 500,
            },
            [],
        ),
        Row(4, {**prod, "name": "엑셀 박스 다", "plate_code": "L999999999"}, []),
    ]
    res = run_import(db, SPECS["items-F"], rows, {"allow_duplicate": True})
    assert [r.action for r in res[:2]] == ["create", "create"], [r.error for r in res]
    assert res[2].error and "판 대장에 없는 판" in res[2].error
    db.refresh(new)
    assert sorted(ll.up for ll in new.lines) == [1, 2] and new.layout_type == "mixed"
    assert new.sheet_length == 788  # 둘째 줄의 판 칸은 쓰지 않았다
    for r in res[:2]:
        it = db.scalar(select(Item).where(Item.code == r.code))
        assert it is not None and it.base_layout_id == new.id
    # 판 대장 목록에서 판 시트 일괄 등록으로, 양식은 판 칸만 (박스 규격 없음)
    page = ok(client, "/masterdata/layouts")
    assert "/masterdata/plates/import" in page
    header = [f.label for f in SPECS["plates"].excel_fields]
    assert (
        "판 코드" in header
        and "원지" in " ".join(header)
        and "length" not in {f.name for f in SPECS["plates"].excel_fields}
    )
    assert "판 코드·이름" in [f.label for f in SPECS["items-F"].excel_fields]
