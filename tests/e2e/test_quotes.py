"""E2E: 견적 화면 (12/31 box_cals 견적 이식). 데모 없이 기준정보만 있으면 된다.

시험용 고객·견적은 끝나면 지운다."""

import re
from collections.abc import Iterator

import pytest
from playwright.sync_api import Locator, Page, expect
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import Session

from app.core.auth.models import AppUser
from app.domain.masterdata.models import (
    Customer,
    Dieline,
    DielineBox,
    DielineLine,
    DielineSet,
    Item,
    SpecRevision,
)
from app.domain.sales import quote_sheet as qs
from app.domain.sales.models import DesignRequest, Quote
from tests.e2e.conftest import E2E_DB, E2E_LOGIN
from tests.e2e.nav import open_detail, open_menu

pytestmark = pytest.mark.e2e
CODE, NAME = "ZE2E2", "이투이견적처"


def _clean(s: Session) -> None:
    s.rollback()
    cust = s.scalar(select(Customer.id).where(Customer.code == CODE))
    if cust is None:
        return
    for q in s.scalars(select(Quote).where(Quote.customer_id == cust)).unique():
        for o in q.options:
            o.dieline_id = None
        s.flush()
        sets = select(DielineSet.id).where(DielineSet.quote_id == q.id)
        for ds in s.scalars(select(DielineSet).where(DielineSet.id.in_(sets))).unique():
            ds.request_id = None
        s.flush()
        for r in s.scalars(select(DesignRequest).where(DesignRequest.quote_id == q.id)).unique():
            s.delete(r)
        s.flush()
        dls = select(Dieline.id).where(Dieline.set_id.in_(sets))
        s.execute(delete(DielineLine).where(DielineLine.dieline_id.in_(dls)))
        s.execute(delete(Dieline).where(Dieline.set_id.in_(sets)))
        s.execute(delete(DielineBox).where(DielineBox.set_id.in_(sets)))
        s.execute(delete(DielineSet).where(DielineSet.quote_id == q.id))
        items = [b.item_id for b in q.boxes]
        s.delete(q)
        s.flush()
        s.execute(delete(SpecRevision).where(SpecRevision.item_id.in_(items)))
        s.execute(delete(Item).where(Item.id.in_(items)))
    s.execute(delete(Customer).where(Customer.id == cust))
    s.commit()


@pytest.fixture
def quote(e2e_user: str) -> Iterator[Quote]:
    """박스 하나, 안 하나, 칼선 의뢰까지 한 견적 (작성자 = E2E 사용자)."""
    engine = create_engine(E2E_DB)
    with Session(engine) as s:
        _clean(s)
        cust = Customer(code=CODE, name=NAME)
        s.add(cust)
        s.flush()
        paper = s.scalar(select(Item).where(Item.category == "P").order_by(Item.id))
        assert paper is not None, "기준정보(원지)가 필요해요"
        box = {
            "name": "이투이 상자", "box_type": "BT05", "paper_item_id": paper.code,
            "length": 120, "width": 60, "height": 180,
        }  # fmt: skip
        q = qs.register_quote(
            s,
            {"customer_id": cust.id, "tiers": "1000/5000"},
            [box],
            dieline={"title": "이투이 칼선"},
        )
        q.created_by = s.scalar(select(AppUser.id).where(AppUser.login == E2E_LOGIN))
        qs.add_option(s, q)
        qs.recalc_quote(s, q)
        s.commit()
        yield q
        _clean(s)
    engine.dispose()


def _open(page: Page, q: Quote) -> Locator:
    open_menu(page, "영업", "견적 관리", "견적")
    return open_detail(page, page.get_by_role("link", name=q.code, exact=True))


def test_sheet_in_panel(logged_in: Page, quote: Quote) -> None:
    """목록 → 패널: 속성·금액 창, 고치면 바로 계산, Esc는 근거 창만 닫는다."""
    panel = _open(logged_in, quote)
    costs = panel.locator(".qs-costs:visible")
    expect(costs).to_contain_text("제조원가")
    price = panel.locator("[name$='-sheet_price']:visible").first
    price.fill("900")
    price.press("Tab")
    expect(costs.locator(".qs-stale")).to_be_visible()
    panel.get_by_role("button", name="저장하고 계산").last.click()
    expect(costs.locator(".qs-stale")).to_be_hidden()
    expect(panel.locator("[name$='-sheet_price']:visible").first).to_have_value("900")
    costs.get_by_role("button", name=re.compile("계산 근거")).first.click()
    detail = logged_in.get_by_role("dialog", name="계산 근거")
    expect(detail).to_contain_text("900.00원")
    logged_in.keyboard.press("Escape")
    expect(detail).to_be_hidden()
    expect(panel).to_be_visible()


def test_link_in_panel_and_back(logged_in: Page, base_url: str, quote: Quote) -> None:
    """견적의 칼선을 누르면 같은 패널에 열리고 '이전 화면'으로 돌아온다 (12/21)."""
    page = logged_in
    panel = _open(page, quote)
    panel.get_by_role("tab", name="박스 · 칼선").click()
    link = panel.locator("a[href^='/design/dielines/']").first
    href = link.get_attribute("href") or ""
    link.click()
    expect(panel.locator(".panel-title")).not_to_have_text(quote.code)
    expect(page).to_have_url(base_url + href)
    expect(page.locator(".v2-shell")).to_have_count(1)
    panel.locator("[data-ui-panel-back]").click()
    expect(panel.locator(".panel-title")).to_have_text(quote.code)
    expect(panel.locator("#quote-main")).to_be_visible()


def test_reload_keeps_panel(logged_in: Page, base_url: str, quote: Quote) -> None:
    """패널을 연 채 새로고침하면 목록 위 패널 그대로. 닫으면 목록, 뒤로 가도 안 열린다 (12/22)."""
    page = logged_in
    panel = _open(page, quote)
    url = re.compile(rf"/sales/quotes/{quote.id}(\?|$)")
    expect(page).to_have_url(url)
    page.reload()
    expect(panel.locator(".panel-title")).to_have_text(quote.code)
    expect(page.locator("main table a[href^='/sales/quotes/']").first).to_be_visible()
    panel.locator(".panel-foot").get_by_role("button", name="닫기").click()
    expect(panel).to_be_hidden()
    expect(page).to_have_url(base_url + "/sales/quotes")
    page.go_back()
    page.wait_for_timeout(300)
    expect(panel).to_be_hidden()


def test_confirm_warns_zero_price(logged_in: Page, quote: Quote) -> None:
    """단가가 0원인 공정은 확정 창과 확인 창에 보인다. 취소하면 그대로."""
    page = logged_in
    panel = _open(page, quote)
    price = panel.locator("[name$='-thomson-price']:visible").first
    price.fill("0")
    price.press("Tab")
    panel.get_by_role("button", name="저장하고 계산").last.click()
    expect(page.locator(".toast")).to_contain_text("저장했어요")
    panel.get_by_role("link", name="견적 확정").click()
    modal = page.locator("#gp-modal")
    expect(modal.locator(".notice:visible")).to_contain_text("톰슨")
    modal.locator(".modal-foot").get_by_role("button", name="견적 확정").click()
    ask = page.locator("dialog.confirm-dialog")
    expect(ask).to_contain_text("단가가 0원인 것이 있어요")
    expect(ask).to_contain_text("톰슨")
    ask.get_by_role("button", name="취소").click()
    expect(modal).to_be_visible()


def test_phone_shows_only(logged_in: Page, base_url: str, quote: Quote) -> None:
    """휴대폰은 보기만: 금액이 먼저, 안 바꿔 보기는 되고, 가로로 넘치지 않는다."""
    page = logged_in
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{base_url}/sales/quotes/{quote.id}")
    expect(page.locator(".qs-costs:visible")).to_contain_text("제조원가")
    expect(page.get_by_role("button", name="저장하고 계산")).to_have_count(0)
    expect(page.get_by_role("link", name="견적 확정")).to_have_count(0)
    for tab in ("견적 시트", "박스 · 칼선", "기본 정보"):
        page.get_by_role("tab", name=re.compile(tab)).click()
        wide = page.evaluate(
            "document.documentElement.scrollWidth - document.documentElement.clientWidth"
        )
        assert wide <= 0, tab
