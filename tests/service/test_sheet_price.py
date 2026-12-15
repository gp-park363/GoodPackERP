"""원지·원단 공급사별 표준 단가 (12/14): 지종·평량(골)·규격별 단가를 견적 시트 단가로 쓴다."""

import json
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core import clock
from app.core.errors import BusinessError
from app.domain.masterdata import service as md
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Item, MaterialPrice, Partner, SheetPrice
from app.domain.sales import service as sales_svc
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Quote
from tests.service.test_stock_location import client  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db


def _item(db: Session, category: str) -> Item:
    it = db.scalar(select(Item).where(Item.category == category))
    assert it is not None
    return it


def _partner(db: Session, code: str) -> Partner:
    p = db.scalar(select(Partner).where(Partner.code == code))
    assert p is not None
    return p


def test_standard_price_matching(db: Session) -> None:
    """규격 일치 줄이 규격 무관 줄보다 먼저, 평량이 다르거나 적용일 전이면 안 쓴다."""
    assert seed_demo(db)
    paper = _item(db, "P")  # MNL 350g 788×1091
    v5 = _partner(db, "V0005")
    rows = md.standard_prices(db, paper)
    assert [(r.partner_id, r.price_unit) for r in rows] == [(v5.id, "REAM")]
    # 다른 평량·미래 적용분은 후보가 아니다
    v1 = _partner(db, "V0001")
    tomorrow = clock.today() + timedelta(days=1)
    for gsm, size, start in ((300, None, None), (350, None, tomorrow)):
        db.add(
            SheetPrice(
                partner_id=v1.id,
                category="P",
                paper_type="MNL",
                gsm=gsm,
                sheet_length=size[0] if size else None,
                sheet_width=size[1] if size else None,
                price_unit="KG",
                unit_price=D(500),
                valid_from=start,
            )
        )
    db.flush()
    assert {r.partner_id for r in md.standard_prices(db, paper)} == {v5.id}
    # 원단은 지종배합·골로 맞춘다
    board = _item(db, "S")  # EF K01 788×1091
    assert [r.price_unit for r in md.standard_prices(db, board)] == ["M2"]


def test_other_size_scaled_by_area(db: Session) -> None:
    """규격이 다른 매·연 단가는 면적 비율로 환산 (12/15). 같은 공급사면 규격 일치·무관이 먼저."""
    assert seed_demo(db)
    paper = _item(db, "P")  # MNL 350g 788×1091
    paper.sheet_length, paper.sheet_width = 605, 505
    v1 = _partner(db, "V0001")
    row = SheetPrice(
        partner_id=v1.id,
        category="P",
        paper_type="MNL",
        gsm=350,
        sheet_length=788,
        sheet_width=1091,
        price_unit="SHT",
        unit_price=D(500),
    )
    db.add(row)
    db.flush()
    assert row in md.standard_prices(db, paper)
    want = D(500) * D(605 * 505) / D(788 * 1091)
    assert md.standard_per_sheet(row, paper) == want
    opt = next(o for o in md.sheet_price_options(db, paper) if o.partner.id == v1.id)
    assert opt.per_sheet == want and "면적 비율" in opt.label
    # 같은 공급사에 규격 무관 줄이 있으면 그 줄
    plain = SheetPrice(
        partner_id=v1.id,
        category="P",
        paper_type="MNL",
        gsm=350,
        price_unit="SHT",
        unit_price=D(300),
    )
    db.add(plain)
    db.flush()
    assert plain in md.standard_prices(db, paper) and row not in md.standard_prices(db, paper)
    # 시트 규격을 모르면 환산하지 않는다
    paper.sheet_length = None
    assert md.standard_per_sheet(row, paper) is None


def test_zero_sheet_price_reason(db: Session) -> None:
    """시트 단가 0원 경고에 이유를 붙인다 (12/15)."""
    assert seed_demo(db)
    paper = _item(db, "P")
    paper.gsm = 999
    db.flush()
    msg = md.sheet_price_missing(db, paper)
    assert "표준 단가가 없어요" in msg and "999g" in msg
    assert "원지·원단이 없어요" in md.sheet_price_missing(db, None)


def test_per_sheet_conversion(db: Session) -> None:
    assert seed_demo(db)
    paper = _item(db, "P")
    area = D(788 * 1091) / D(1_000_000)
    assert md.per_sheet_price("SHT", D(200), paper) == D(200)
    assert md.per_sheet_price("REAM", D(95000), paper) == D(190)
    assert md.per_sheet_price("M2", D(100), paper) == D(100) * area
    assert md.per_sheet_price("KG", D(1000), paper) == D(1000) * 350 * area / 1000
    assert md.per_sheet_price("KG", D(1000), _item(db, "S")) is None  # 원단은 평량 없음


def test_options_item_price_first_then_standard(db: Session) -> None:
    """공급사마다 품목 단가(자재 단가)가 먼저, 없으면 표준 단가. 싼 순."""
    assert seed_demo(db)
    paper, board = _item(db, "P"), _item(db, "S")
    opts = md.sheet_price_options(db, paper)
    assert [(o.partner.code, o.source, o.per_sheet) for o in opts] == [
        ("V0004", "품목 단가", D(180)),
        ("V0005", "표준 단가", D(190)),
    ]
    assert "연(500매) 95,000원" in opts[1].label and "MNL 350g 788×1091" in opts[1].label
    b = md.sheet_price_options(db, board)
    assert [o.partner.code for o in b] == ["V0005", "V0004"]  # ㎡ 290 → 249.3원 < 260원
    assert b[0].per_sheet.quantize(D("0.1")) == D("249.3")


def test_quote_default_falls_back_to_standard(db: Session) -> None:
    """품목 단가가 없으면 견적 시트 단가는 표준 단가 중 가장 싼 값."""
    assert seed_demo(db)
    paper = _item(db, "P")
    assert sales_svc.sheet_unit_price(db, paper) == D(180)
    db.execute(delete(MaterialPrice))
    db.flush()
    assert sales_svc.sheet_unit_price(db, paper) == D(190)


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"category": "P", "paper_type": "MNL", "price_unit": "REAM"}, "평량"),
        ({"category": "S", "mix": "K01", "price_unit": "M2"}, "골"),
        ({"category": "S", "mix": "K01", "flute": "EF", "price_unit": "KG"}, "kg"),
        (
            {
                "category": "P",
                "paper_type": "MNL",
                "gsm": 350,
                "sheet_length": 788,
                "price_unit": "REAM",
            },
            "장·폭",
        ),
        ({"category": "P", "paper_type": "MNL", "gsm": 350, "price_unit": "SHT"}, "규격 무관"),
    ],
)
def test_check_sheet_price(values: dict[str, object], message: str) -> None:
    with pytest.raises(BusinessError, match=message):
        md.check_sheet_price(dict(values))


def test_screens_and_apply_on_quote(
    client: Callable[..., TestClient],  # noqa: F811
    db: Session,
) -> None:
    assert seed_demo(db) and seed_sales_demo(db)
    # 등록·수정은 영업만 (12/14). 구매는 조회만
    purchasing = client("purchasing")
    assert "원지·원단 표준 단가" in purchasing.get("/masterdata/sheet-prices").text
    assert purchasing.get("/masterdata/sheet-prices/new").status_code == 403
    sales = client("sales")
    v1 = _partner(db, "V0001")
    v1.kind = "both"  # 공급사만 고를 수 있다 (외주 전용은 목록에 없음)
    db.flush()
    r = sales.post(
        "/masterdata/sheet-prices/new",
        data={
            "partner_id": v1.code,
            "category": "P",
            "paper_type": "MNL",
            "gsm": "350",
            "sheet_length": "788",
            "sheet_width": "1091",
            "price_unit": "SHT",
            "unit_price": "175",
            "is_active": "on",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    assert db.scalar(select(SheetPrice).where(SheetPrice.partner_id == v1.id)) is not None

    q = db.scalar(select(Quote))
    assert q is not None
    q.status = "draft"  # 데모 견적은 제출 상태. 작성 상태에서만 바꿀 수 있다
    db.flush()
    line = q.lines[0]
    page = sales.get(f"/sales/quotes/{q.id}").text
    assert "공급사별 시트 단가" in page and v1.name in page
    r = sales.post(
        f"/sales/quotes/{q.id}/lines/{line.id}/sheet-price",
        data={"which": "sheet", "partner_id": str(v1.id)},
    )
    toast = json.loads(r.headers["HX-Trigger"])["toast"]["message"]
    assert r.status_code == 200 and toast == f"{v1.name} 단가로 다시 계산했어요"
    assert line.sheet_price == D(175)
    v5 = _partner(db, "V0005")
    sales.post(
        f"/sales/quotes/{q.id}/lines/{line.id}/sheet-price",
        data={"which": "liner", "partner_id": str(v5.id)},
    )
    assert line.liner_price.quantize(D("0.1")) == D("249.3")
