"""M2 화면: 견적·디자인·수주 화면이 열리고, 견적 → 컨펌 → 수주 확정 흐름이 화면으로 된다."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Design, Quote, SalesOrder
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db


@pytest.fixture
def sales(client: TestClient, db: Session) -> TestClient:  # noqa: F811
    assert seed_sales_demo(db)
    return client


def _one[T](db: Session, model: type[T]) -> T:
    obj = db.scalar(select(model))
    assert obj is not None
    return obj


def test_sales_screens_open(sales: TestClient, db: Session) -> None:
    q, o = _one(db, Quote), _one(db, SalesOrder)
    d = db.scalar(select(Design).where(Design.code == "I001050005100-D01-00"))
    assert d is not None
    assert q.code in ok(sales, "/sales/quotes")
    page = ok(sales, f"/sales/quotes/{q.id}?step=3")
    assert "1,900" in page and "공정비 산출 근거" in page
    ok(sales, "/sales/quotes/new")
    designs = ok(sales, "/sales/designs?tab=sent&who=all")
    # 컨펌 대기 탭만 (담당은 전체)
    assert "I001050005100-D01-00" in designs and "F001050002300-D01-00" not in designs
    assert "F001050002300-D01-00" in ok(sales, "/sales/designs?tab=all&who=all")
    page = ok(sales, f"/sales/designs/{d.id}")
    assert "진행 현황" in page and "컨펌 기록" in page and "회신 기록" not in page
    ok(sales, "/sales/designs/new?item=F001050002300")
    listing = ok(sales, "/sales/orders")
    assert o.code in listing and "디자인 대기" in listing
    ok(sales, "/sales/orders/new")
    for tab in ("lines", "jobs", "check", "history"):
        ok(sales, f"/sales/orders/{o.id}?tab={tab}")
    check = sales.get(
        f"/sales/orders/{o.id}?tab=check", headers={"HX-Request": "true", "HX-Target": "tab"}
    ).text
    assert "<html" not in check and "컨펌 완료가 아니에요" in check
    jobs = ok(sales, f"/sales/orders/{o.id}?tab=jobs")
    assert "L00105001201" in jobs and "PP04" in jobs
    nav = ok(sales, "/sales/orders")
    assert 'href="/sales/quotes"' in nav  # 왼쪽 메뉴 열림 (M2)


def test_confirm_design_then_order(sales: TestClient, db: Session) -> None:
    """시나리오 9를 화면으로: 디자인 컨펌 전에도 1차 확정 → 속지 디자인 컨펌 → 납기 확정."""
    from tests.service.test_release import ready_specs

    ready_specs(db)  # 박스 인쇄 사양·칼사이즈, 속지 칼사이즈 확정 (12/18)
    o = _one(db, SalesOrder)
    r = sales.post(f"/sales/orders/{o.id}/confirm", follow_redirects=False)
    assert r.status_code == 303 and o.status == "confirmed"
    assert "디자인 미확정" in ok(sales, f"/sales/orders/{o.id}")

    d = db.scalar(select(Design).where(Design.code == "I001050005100-D01-00"))
    assert d is not None
    r = sales.post(
        f"/sales/designs/{d.id}/confirm",
        data={"confirmed_by_name": "김담당"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and d.status == "confirmed"

    box = next(ln for ln in o.lines if ln.parent_line_id is None)
    # 인쇄 사양은 판에 하나 (12/24): 데모 박스·속지는 한 판이라 박스로 확정한 판 인쇄 사양을
    # 속지도 쓴다 → 고객 컨펌이면 납기 확정
    r = sales.post(f"/sales/orders/{o.id}/lines/{box.id}/due-confirm")
    assert r.status_code == 200 and box.due_confirmed_at is not None
