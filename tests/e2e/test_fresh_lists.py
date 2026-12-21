"""다른 창에서 기준정보를 등록하고 돌아오면 열려 있던 화면의 고르기 목록에 바로 보인다 (12/21).

시험용 고객·공급사는 끝나면 지운다.
"""

from collections.abc import Iterator

import pytest
from playwright.sync_api import Page, expect
from sqlalchemy import create_engine, delete
from sqlalchemy.orm import Session

from app.domain.masterdata.models import Customer, Partner
from tests.e2e.conftest import E2E_DB

pytestmark = pytest.mark.e2e
CODE, NAME = "ZE2E1", "이투이새거래처"


@pytest.fixture
def db(e2e_user: str) -> Iterator[Session]:
    engine = create_engine(E2E_DB)

    def clean(s: Session) -> None:
        s.rollback()
        for model in (Customer, Partner):
            s.execute(delete(model).where(model.code == CODE))
        s.commit()

    with Session(engine) as s:
        clean(s)
        yield s
        clean(s)
    engine.dispose()


def come_back(page: Page) -> None:
    """다른 창에 갔다가 돌아온 것과 같은 신호 (headless 창은 늘 활성이라 직접 보낸다)."""
    with page.expect_response(lambda r: r.request.resource_type == "fetch"):
        page.evaluate("window.dispatchEvent(new Event('blur'))")
        page.evaluate("window.dispatchEvent(new Event('focus'))")


def test_new_customer_in_open_quote(logged_in: Page, base_url: str, db: Session) -> None:
    page = logged_in
    page.goto(base_url + "/sales/quotes")
    page.locator("a[href='/sales/quotes/new']").first.click()
    modal = page.locator("#gp-modal")
    customer = modal.get_by_role("combobox").first
    customer.fill(NAME)
    expect(modal.get_by_text("찾는 이름이 없어요").first).to_be_visible()
    margin = modal.locator("input[inputmode=decimal]").first
    margin.fill("17")

    db.add(Customer(code=CODE, name=NAME))
    db.commit()
    come_back(page)
    # 이미 쳐 둔 이름은 등록된 고객으로 이어지고, 다른 칸에 넣은 값은 그대로
    expect(modal.locator(".combo").first.locator("input[type=hidden]")).to_have_value(CODE)
    expect(customer).to_have_value(NAME)
    expect(margin).to_have_value("17")
    customer.fill("이투이새")
    expect(modal.get_by_role("option").filter(has_text=NAME)).to_be_visible()


def test_new_supplier_in_open_purchase(logged_in: Page, base_url: str, db: Session) -> None:
    page = logged_in
    page.goto(base_url + "/purchase/orders/new")
    supplier = page.locator("select[name=partner_id]")
    supplier.select_option(index=1)
    picked = supplier.input_value()
    page.locator("[name=qty-1]").fill("30")

    db.add(Partner(code=CODE, name=NAME, kind="supply"))
    db.commit()
    come_back(page)
    expect(supplier.locator("option", has_text=NAME)).to_have_count(1)
    expect(supplier).to_have_value(picked)
    expect(page.locator("[name=qty-1]")).to_have_value("30")
