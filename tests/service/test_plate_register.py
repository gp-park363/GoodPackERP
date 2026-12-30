"""판 대장 (12/24): 기준정보 메뉴, 기본은 정식 코드 판(견적 판은 고를 때만), 목형 있음/없음,
상세는 판 사양·판 공정·앉은 제품·목형·판·쓰인 곳·이력 탭."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item, Layout, LayoutTool
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import QuoteLine
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db
BOX = "F001050002300"


def _box(db: Session) -> Item:
    it = db.scalar(select(Item).where(Item.code == BOX))
    assert it is not None
    return it


def test_list_hides_quote_plates_by_default(client: TestClient, db: Session) -> None:  # noqa: F811
    box = _box(db)
    lay = box.plate
    assert lay is not None and not lay.code_pending
    quote_plate = md.new_plate(db, box, quote=(None, "QT-TEST-001"), copy_from=lay)
    box.base_layout_id = lay.id  # 기준 판은 그대로 (견적 판만 하나 더)
    db.flush()
    page = ok(client, "/masterdata/layouts")
    assert '<h1 class="page-title">기준</h1>' in page and lay.code in page
    assert quote_plate.code not in page and "견적 판(임시 코드)은 빼고" in page
    assert quote_plate.code in ok(client, "/masterdata/layouts?quote=on")
    assert "견적 판" in page  # 지표: 견적 판 수
    # 원지 이름으로 찾기
    sheet = db.get(Item, lay.sheet_item_id)
    assert sheet is not None
    assert lay.code in ok(client, f"/masterdata/layouts?q={sheet.name}")


def test_list_die_filter(client: TestClient, db: Session) -> None:  # noqa: F811
    with_die = db.scalars(
        select(Layout)
        .join(LayoutTool, LayoutTool.layout_id == Layout.id)
        .where(LayoutTool.kind == "MD", Layout.code_pending.is_(False))
    ).first()
    without = db.scalars(
        select(Layout).where(
            Layout.code_pending.is_(False),
            ~select(LayoutTool.id)
            .where(LayoutTool.layout_id == Layout.id, LayoutTool.kind == "MD")
            .exists(),
        )
    ).first()
    assert with_die is not None and without is not None
    yes, no = ok(client, "/masterdata/layouts?die=yes"), ok(client, "/masterdata/layouts?die=no")
    assert with_die.code in yes and with_die.code not in no
    assert without.code in no and without.code not in yes


def test_detail_tabs(client: TestClient, db: Session) -> None:  # noqa: F811
    seed_sales_demo(db)
    box = _box(db)
    lay = box.plate
    assert lay is not None
    page = ok(client, f"/masterdata/layouts/{lay.id}")
    for label in ("판 사양", "판 공정", "앉은 제품", "목형·판", "쓰인 곳", "이력"):
        assert f">{label}</a>" in page
    assert 'id="plate-spec"' in page and 'id="tools"' not in page
    part = client.get(
        f"/masterdata/layouts/{lay.id}?tab=tools",
        headers={"HX-Request": "true", "HX-Target": "tab"},
    )
    assert 'id="tools"' in part.text and "<html" not in part.text
    ql = db.scalars(select(QuoteLine).where(QuoteLine.layout_id == lay.id)).first()
    usage = ok(client, f"/masterdata/layouts/{lay.id}?tab=usage")
    if ql is not None:
        assert f"/sales/quotes/{ql.quote_id}" in usage
    assert "견적" in usage and "고객 발주" in usage and "Job" in usage
    # 새 버전 → 이력 탭에 두 버전
    if lay.status == "draft":
        md.confirm_layout(db, lay)
    new = md.new_layout_version(db, lay)
    hist = ok(client, f"/masterdata/layouts/{new.id}?tab=history")
    assert lay.code in hist and new.code in hist and "변경 이력" in hist
    assert ok(client, f"/masterdata/layouts/{lay.id}?tab=nope")  # 모르는 탭은 판 사양
