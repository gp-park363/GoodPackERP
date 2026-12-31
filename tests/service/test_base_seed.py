"""기준정보 넣기·모두 비우기 (12/31, 가이드 5단계): 단가 확인값은 가이드 3.4, box_cals와 같다."""

from decimal import ROUND_HALF_UP, Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.calc import process_price as pp
from app.core import clock
from app.core.announce import Announcement
from app.core.auth.models import AppUser
from app.core.auth.service import create_user
from app.core.errors import BusinessError
from app.domain.masterdata import service as md
from app.domain.masterdata.base_seed import (
    applied_price_version,
    apply_prices,
    price_version,
    seed_base,
)
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import (
    CodeValue,
    Customer,
    Item,
    Partner,
    PrepRate,
    ProcessDetail,
    ProcessRate,
    ProcessRateTier,
    SheetPrice,
    SheetPriceSize,
)
from app.domain.masterdata.service import calc_rate
from app.domain.masterdata.sheet_size import SheetSize
from app.domain.reset import relink_portal, wipe_all
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

D = Decimal
TABLES = (
    Partner,
    Item,
    SheetPrice,
    SheetPriceSize,
    ProcessRate,
    ProcessRateTier,
    CodeValue,
    PrepRate,
)


def _counts(db: Session) -> dict[str, int]:
    return {t.__tablename__: db.scalar(select(func.count()).select_from(t)) or 0 for t in TABLES}


@pytest.fixture
def base(db: Session) -> Session:
    seed_base(db)
    return db


def test_seed_twice_is_the_same(base: Session) -> None:
    n = _counts(base)
    assert (n["partner"], n["sheet_price"], n["sheet_price_size"]) == (8, 563, 240)
    assert (n["process_rate"], n["process_rate_tier"]) == (81, 111)
    assert set(base.scalars(select(PrepRate.amount))) == {D(100000)} and n["prep_rate"] == 8
    row = base.scalars(select(SheetPrice).order_by(SheetPrice.id)).first()
    assert row is not None
    row.unit_price = D(1234)  # 화면에서 고친 단가
    base.flush()
    assert seed_base(base) == []
    assert _counts(base) == n
    assert row.unit_price == D(1234)


def test_apply_confirmed_prices(db: Session) -> None:
    """확정 단가 (12/31): 배포 때 원지·원단 표준 단가와 사내 공정 단가를 CSV 그대로로 바꾼다.
    옛 단가·화면에서 고친 단가는 확정본이 바뀔 때만 덮어쓰고, 외주 단가는 그대로 둔다."""
    seed_demo(db)  # 옛 기준정보 위에 (운영 서버처럼)
    outsource = db.scalar(select(func.count()).where(ProcessRate.partner_id.is_not(None)))
    assert db.scalar(select(func.count()).select_from(SheetPrice))
    seed_base(db)
    log = apply_prices(db)
    assert len(log) == 1 and price_version() in log[0]
    assert applied_price_version(db) == price_version()
    n = _counts(db)
    assert (n["sheet_price"], n["sheet_price_size"]) == (563, 240)
    internal = select(func.count()).where(ProcessRate.partner_id.is_(None))
    assert db.scalar(internal) == 81 and n["process_rate_tier"] >= 111
    assert db.scalar(select(func.count()).where(ProcessRate.partner_id.is_not(None))) == outsource
    # 데모의 옛 표준 단가는 없어지고 확정본의 공급사 8곳만 남는다
    suppliers = {r.partner.name for r in db.scalars(select(SheetPrice)).unique()}
    assert len(suppliers) == 8 and "한솔깨나" in suppliers
    _check_values(db)

    # 같은 확정본이면 다시 돌려도 화면에서 고친 값이 남는다
    row = db.scalars(select(SheetPrice).order_by(SheetPrice.id)).first()
    assert row is not None
    row.unit_price = D(1234)
    db.flush()
    assert apply_prices(db) == []
    assert row.unit_price == D(1234)


def test_seed_on_top_of_demo(db: Session) -> None:
    """데모가 V0001~V0005를 먼저 쓰고 있어도 협력사를 섞지 않는다."""
    seed_demo(db)
    seed_base(db)
    codes = {p.name: p.code for p in db.scalars(select(Partner))}
    assert codes["A코팅"] == "V0001" and codes["한솔깨나"] > "V0005"
    assert len(set(codes.values())) == len(codes) == 13
    price = db.scalar(
        select(SheetPrice).where(SheetPrice.gsm == 300, SheetPrice.paper_type == "SCB")
    )
    assert price is not None and price.partner.name == "한솔깨나"


def _price(db: Session, code: str, supplier: str) -> tuple[SheetPrice, Item]:
    sheet = db.scalars(select(Item).where(Item.code == code)).one()
    row = next(r for r in md.standard_prices(db, sheet, SheetSize()) if r.partner.name == supplier)
    return row, sheet


CHECKS = (  # 품목, 공급사, 시트, 지금 방식, 새 방식
    ("PSCB300", "한솔깨나", (788, 1091), "253.8", "253.8"),
    ("PSCB300", "한솔깨나", (720, 1000), "212.6", "238.7"),
    ("PSCB300", "한솔깨나", (700, 500), "103.3", "121.8"),
    ("SS18FB", "신안", (700, 1000), "208.6", "219.0"),
    ("SS18FB", "신안", (600, 820), "146.6", "152.0"),
    ("SS18FB", "산성", (700, 1000), "206.5", "216.8"),
    ("SS18FB", "산성", (600, 820), "145.1", "150.5"),
)


def _check_values(db: Session) -> None:
    """가이드 3.4: 지금 방식(면적)과 새 방식(전지·원단 폭). kg·㎡ 단가는 아직 지금 방식을 쓴다."""
    for code, supplier, size, now, fitted in CHECKS:
        row, sheet = _price(db, code, supplier)
        s = SheetSize(*size)
        current = md.standard_per_sheet(db, row, sheet, s)
        fit = md.fitted_per_sheet(db, row, sheet, s)
        assert current is not None and fit is not None
        got = (current.quantize(D("0.1"), ROUND_HALF_UP), fit[0].quantize(D("0.1"), ROUND_HALF_UP))
        assert got == (D(now), D(fitted)), (code, supplier, size)


def _check_ream(base: Session) -> None:
    """연 단가 원지는 전지마다 단가가 다르다: 가장 싼 연 단가로 뭉뚱그리지 않는다."""
    row, sheet = _price(base, "PMOJ070", "무림")
    assert {(s.sheet_length, s.sheet_width): s.ream_price for s in row.sizes} == {
        (788, 1091): D("44101.2"),
        (939, 636): D("30630.6"),
    }
    assert md.standard_per_sheet(base, row, sheet, SheetSize(788, 1091)) == D("44101.2") / 500
    assert md.standard_per_sheet(base, row, sheet, SheetSize(600, 900)) == D("30630.6") / 500
    assert md.standard_per_sheet(base, row, sheet, SheetSize(1200, 1200)) is None  # 안 들어감
    option = next(
        o for o in md.sheet_price_options(base, sheet, SheetSize(788, 1091))
        if o.partner.name == "무림"
    )  # fmt: skip
    assert "44,101원, 788×1091 전지" in option.label


def _charge(db: Session, ctx: md.RateContext, sheets: int, price: Decimal | None = None) -> Decimal:
    rate = md.find_rate(db, "OP05", None, None, ctx)
    assert rate is not None
    return pp.charge(
        calc_rate(rate, price),
        pp.Work(sheets=sheets, qty=sheets * ctx.up, area=D(1), press=ctx.press),
    ).amount


def _check_thomson(base: Session) -> None:
    dg = md.RateContext(die_press="dg", material="paper", up=2)
    assert _charge(base, dg, 3000) == D(75000)  # 25원 × 3,000
    assert _charge(base, dg, 1000) == D(55000)  # 최소
    assert _charge(base, dg, 5000) == D(115000)  # 5,000매부터 23원
    eb = md.RateContext(die_press="hl", material="board", flute="EB", ply="double", up=1)
    assert _charge(base, eb, 3000) == D(300000)
    # 한계 초과: 0원에서 시작하고 담당자가 넣은 단가로 계산
    over = md.RateContext(die_press="out", material="paper", up=2)
    assert _charge(base, over, 3000) == 0
    assert _charge(base, over, 3000, D(150)) == D(450000)


def _check_back(base: Session) -> None:
    """뒤 원지·뒷면 조건 (7-2): 원지+원지 합지, 양면합지 2차, 뒷면 인쇄에 따른 코팅 단가."""
    spec: Any = SimpleNamespace(
        liner_item_id=None, sheet_item_id=None, back_item_id=1, print_method="offset",
        back_method=None, front_colors=4, back_colors=None, blank_length=700, blank_width=500,
        sheet_length=720, sheet_width=520,
    )  # fmt: skip
    ctx = md.rate_context(base, spec)
    assert (ctx.mama, ctx.printed, ctx.back_printed) == (True, True, False)

    def price(code: str, c: md.RateContext, **kw: Any) -> Decimal:
        rate = md.find_rate(base, code, None, None, c, **kw)
        assert rate is not None
        return rate.unit_price

    assert price("OP04", ctx) == 100
    board = md.RateContext(material="board", flute="FE", ply="single")
    assert (price("OP04", board), price("OP04", board, ply="double")) == (80, 110)
    by_print = base.scalars(select(ProcessRate).where(ProcessRate.printed.is_not(None))).all()
    detail = by_print[0].process_detail_id
    sides = [md.find_rate(base, "OP02", detail, None, ctx, on_back=b) for b in (False, True)]
    assert [r.printed for r in sides if r] == [True, False]


def _check_details(base: Session) -> None:
    """세부 공정마다 사내 단가가 있다. 싸바리·조립은 개당 0원에서 시작한다."""
    for d in base.scalars(select(ProcessDetail)):
        assert md.find_rate(base, d.process_code, d.id, None, md.RateContext()), d.name
    for proc in ("OP09", "OP10"):
        rate = md.find_rate(base, proc, None, None, md.RateContext())
        assert rate is not None and (rate.unit_code, rate.needs_price) == ("EA", True)


def test_prices_match_box_cals(base: Session) -> None:
    _check_values(base)
    _check_ream(base)
    _check_thomson(base)
    _check_details(base)
    _check_back(base)


def test_flute_code_gets_f(db: Session) -> None:
    assert [md.pad_code(db, "flute", c) for c in ("B", "B0", "FB", "EB", "F")] == [
        "FB", "FB", "FB", "EB", "FF",
    ]  # fmt: skip
    assert md.pad_code(db, "mix", "S1") == "S10"
    with pytest.raises(BusinessError):
        md.pad_code(db, "flute", "ABC")


def _portal_user(db: Session) -> int:
    partner = db.scalars(select(Partner).where(Partner.name == "A코팅")).one()
    user = create_user(
        db, "portal-a", "포털", "portal-password-1", kind="partner", partner_id=partner.id
    )
    db.flush()
    return user.id


def test_wipe_keeps_accounts_and_settings(db: Session) -> None:
    seed_demo(db)
    uid = _portal_user(db)
    db.add(Announcement(app="erp", title="점검", starts_at=clock.now()))
    db.flush()

    _, links = wipe_all(db)
    seed_base(db)
    log = relink_portal(db, links)

    assert db.scalar(select(func.count()).select_from(Customer)) == 0
    assert db.scalar(select(func.count()).select_from(Item).where(Item.category == "F")) == 0
    assert db.scalar(select(func.count()).select_from(Announcement)) == 1
    # 새 V0001은 다른 회사(한솔깨나)라 잇지 않고 계정을 멈춘다
    kept = db.get_one(AppUser, uid)
    linked = db.get_one(Partner, kept.partner_id)
    assert (linked.name, linked.is_active, kept.is_active) == ("A코팅", False, False)
    assert linked.code == "V0009"
    assert any("portal-a" in line and "사용 중지" in line for line in log)


def test_relink_by_name(db: Session) -> None:
    seed_demo(db)
    uid = _portal_user(db)
    _, links = wipe_all(db)
    seed_base(db)
    seed_demo(db)  # A코팅은 이번에 다른 번호를 받는다
    relink_portal(db, links)
    kept = db.get_one(AppUser, uid)
    assert kept.is_active
    linked = db.get_one(Partner, kept.partner_id)
    assert linked.name == "A코팅" and linked.code != "V0001" and linked.is_active


def test_price_lists_show_code_names(client: TestClient, db: Session) -> None:  # noqa: F811
    """단가 목록은 코드만이 아니라 이름 (코드)로 보인다."""
    db.add(PrepRate(kind="design", amount=D(100000)))
    db.flush()
    assert "디자인비 (design)" in ok(client, "/masterdata/prep-rates")
    assert "SC (SCB)" in ok(client, "/masterdata/sheet-prices")
