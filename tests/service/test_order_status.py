"""영업 › 발주서로 만든 일 현황 (12/30 메뉴 정리): 디자인·목형 의뢰, 원지·원단 발주, 생산 오더."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.domain.sales import order_convert as oc
from app.domain.sales import service as sales
from app.domain.sales.models import DesignRequest
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처
from tests.service.test_order_convert import DUE, _confirm_dieline, _quote

pytestmark = pytest.mark.db


def test_status_pages(client: TestClient, db: Session) -> None:  # noqa: F811
    q = _quote(db)
    gift, inner = (b.item for b in q.boxes)
    _confirm_dieline(db, q, {gift.id: 2, inner.id: 3})
    o = oc.order_from_quote(db, q, due_date=DUE)
    for kind in ("design", "die", "production"):  # 확정 전에는 없다
        assert o.code not in ok(client, f"/sales/order-status/{kind}")
    sales.confirm_order(db, o)
    req = db.query(DesignRequest).filter(DesignRequest.order_id == o.id).one()
    page = ok(client, "/sales/order-status/design")
    assert o.code in page and req.code in page and "디자인 의뢰 현황" in page
    assert "의뢰함" in ok(client, "/sales/order-status/die")
    assert client.get("/sales/order-status/sheet").status_code == 404  # 원지·원단 화면 위로
    page = ok(client, "/sales/sheet-orders")  # 발주해야 할 것 + 발주서 목록 한 화면
    assert "발주해야 할 것" in page and o.code in page and "초안 (발주 전)" in page
    page = ok(client, "/sales/order-status/production")
    assert "생산관리 확인 대기" in page and 'href="/production/orders"' in page
    assert client.get("/sales/order-status/nope").status_code == 404
    # 메뉴 (12/30): 발주서 관리 · 디자인 관리 · 목형 관리 · 원지·원단·부속품 관리 · 생산 관리 ·
    # 박·수지 관리 (단가는 12/31 기준 › 단가 대장)
    page = ok(client, "/sales/orders")
    for part in ("발주서 관리", "디자인 관리", "목형 관리", "원지·원단·부속품 관리", "생산 관리"):
        assert part in page
    assert "박·수지 관리" in page and "order-work-tabs" not in page
    page = ok(client, "/sales/sheet-orders")  # 아래 탭: 원지·원단 · 부속품
    assert 'href="/purchase/accessories"' in page and "order-work-tabs" not in page
    page = ok(client, "/sales/order-status/production")
    assert "외주 발주 현황" in page
    assert "박·수지판 발주 현황" in ok(client, "/sales/tooling")
