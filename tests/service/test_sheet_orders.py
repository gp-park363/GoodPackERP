"""영업 › 원지·원단 발주 (12/14): 원지·원단만 든 발주는 영업이 관리한다."""

from urllib.parse import quote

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
    assert labels == [  # 묶음 (12/30): 견적 관리 + 발주 여섯 (단가는 12/31 기준 › 단가 대장)
        "견적 관리",
        "발주서 관리",
        "디자인 관리",
        "목형 관리",
        "원지·원단·부속품 관리",
        "생산 관리",
        "박·수지 관리",
    ]
    subs = {
        "/sales/quotes": ["견적", "견적품", "칼선 의뢰"],
        "/sales/orders": ["발주서", "변경 비용", "디자인 의뢰"],  # 디자인 의뢰 12/31 이동
        "/sales/sheet-orders": ["원지·원단", "부속품"],
        "/sales/order-status/production": ["생산 오더 현황", "외주 발주 현황"],
        "/sales/tooling": ["박·수지판 대장", "박·수지판 발주 현황"],
    }
    c.cookies.set("gp-menu", quote("영업"))  # 영업 메뉴에서 누른 것처럼
    for url, want in subs.items():
        page = ok(c, url)
        seg = page.split('class="v2-subtabs"')[1].split("</nav>")[0]
        assert [t.split(">")[-1] for t in seg.split("</a>")[:-1]] == want, url
    # 단가 대장 (12/31): 영업 › 단가 관리에서 기준 › 단가 대장으로. 영업 메뉴에는 없다
    assert "/masterdata/sheet-prices" not in tabs
    for url in ("/masterdata/outsource-rates", "/masterdata/die-rates"):
        c.cookies.set("gp-menu", quote("영업"))
        page = ok(c, url)
        assert '<h1 class="page-title">기준</h1>' in page
        seg = page.split('class="v2-subtabs"')[1].split("</nav>")[0]
        assert [t.split(">")[-1] for t in seg.split("</a>")[:-1]] == [
            "원지·원단 표준 단가",
            "부속품 구매 단가",
            "사내 공정 단가",
            "외주 공정 단가",
            "목형 단가",
            "박·수지판 단가",
            "준비비 기준 단가",
        ], url

    page = ok(c, "/sales/sheet-orders?view=all")
    assert f'href="/sales/sheet-orders/{sheet.id}"' in page
    others = [po for po in pos if not is_sheet_po(po)]
    for po in others:
        assert po.code not in page
    detail = ok(c, f"/sales/sheet-orders/{sheet.id}")
    assert "발주 취소" in detail and "회신 대리 입력" not in detail  # 대리 입력은 생산관리 (12/18)
    r = c.post(
        f"/purchase/orders/{sheet.id}/cancel",
        data={"reason": "발주서 취소"},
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
