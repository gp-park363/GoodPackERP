"""영업 › 원지·원단 발주 (12/14): 원지·원단만 든 발주는 영업이 관리한다."""

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.material.models import PurchaseOrder
from app.web.erp.routers.purchase import is_sheet_po
from tests.service.test_masterdata_web import client, login_as, ok  # noqa: F401  같은 픽스처
from tests.service.test_production_web import m3  # noqa: F401


def test_sales_manages_sheet_orders(m3: TestClient, db: Session, make_user) -> None:  # noqa: F811
    pos = list(db.scalars(select(PurchaseOrder)))
    sheet = next(po for po in pos if is_sheet_po(po))
    assert sheet.status == "sent"

    c = login_as(("sales",), make_user)
    nav = ok(c, "/sales/quotes")
    assert '<h1 class="page-title">영업</h1>' in nav
    tabs = nav.split('class="tabs v2-tabs"')[1].split("</nav>")[0]
    labels = [t.split(">")[-1] for t in tabs.split("</a>")[:-1]]
    assert labels == [
        "견적", "수주", "원지·원단 발주", "생산 확정", "변경 비용", "견적품",
        "박·수지판 발주", "외주 단가", "박·수지판 단가",
    ]  # fmt: skip

    page = ok(c, "/sales/sheet-orders?view=all")
    assert f'href="/sales/sheet-orders/{sheet.id}"' in page
    others = [po for po in pos if not is_sheet_po(po)]
    for po in others:
        assert po.code not in page
    detail = ok(c, f"/sales/sheet-orders/{sheet.id}")
    assert "발주 취소" in detail and "회신 대리 입력" in detail  # 영업이 처리한다
    r = c.post(
        f"/purchase/orders/{sheet.id}/cancel",
        data={"reason": "수주 취소"},
        headers={"referer": f"http://testserver/sales/sheet-orders/{sheet.id}"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"].startswith(
        f"/sales/sheet-orders/{sheet.id}"
    )
    assert sheet.status == "cancelled"
    # 원지·원단이 아닌 발주는 구매 권한이 있어야 한다
    for po in others:
        assert c.post(f"/purchase/orders/{po.id}/send").status_code == 403
        assert c.get(f"/sales/sheet-orders/{po.id}").status_code == 404
    # 구매 화면은 그대로 모든 발주
    assert sheet.code in ok(m3, "/purchase/orders?view=all")
