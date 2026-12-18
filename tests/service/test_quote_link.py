"""v1.4 8단계: 견적 연동 — 인쇄 사양 디자인부 확정(요청값·확정값), 견적 줄 산출 기준·다시 산출,
견적 차수, 고객용 견적서 (3.2·3.12)."""

from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core.errors import BusinessError
from app.domain.masterdata import service as md
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Item
from app.domain.sales import service as sales
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Quote, QuoteLine
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db

BOX = "F001050002300"


@pytest.fixture
def demo(db: Session) -> Session:
    assert seed_demo(db)
    assert seed_sales_demo(db)
    return db


def _box(db: Session) -> Item:
    it = db.scalar(select(Item).where(Item.code == BOX))
    assert it is not None
    return it


def _quote(db: Session) -> tuple[Quote, QuoteLine]:
    box = _box(db)
    q = sales.create_quote(db, {"customer_id": box.customer_id})
    ln = sales.add_quote_line(db, q, box.id, tiers="1000, 3000")
    return q, ln


def test_confirm_print_same_and_changed(demo: Session) -> None:
    box = _box(demo)
    assert md.print_source(box) == "requested"
    rev = box.spec_rev
    md.confirm_print(demo, box, md.print_values(box))  # 요청값 그대로 확정
    assert md.print_source(box) == "confirmed" and box.print_requested is None
    assert box.spec_rev == rev  # 바뀐 칸이 없으면 차수 그대로

    front = box.front_colors or 0
    with pytest.raises(BusinessError, match="사유"):
        md.confirm_print(demo, box, {"front_colors": front + 1})
    md.confirm_print(demo, box, {"front_colors": front + 1}, "별색 추가")
    assert box.front_colors == front + 1 and box.spec_rev == rev + 1
    assert box.print_requested is not None and box.print_requested["front_colors"] == front
    assert box.print_confirm_reason == "별색 추가" and md.print_source(box) == "confirmed"
    rev_row = md.spec_revision(demo, box.id, box.spec_rev)
    assert rev_row.reason_kind == "design" and "front_colors" in rev_row.changes

    # 담당 잠금 (12/18): 확정 뒤 영업은 인쇄 칸·코팅을 못 고친다. 디자인실이 풀면 다시 요청값
    with pytest.raises(BusinessError, match="디자인실"):
        md.update_item(demo, box, {"back_colors": (box.back_colors or 0) + 1}, allow_duplicate=True)
    with pytest.raises(BusinessError, match="디자인실"):
        md.update_item(demo, box, {"coating": "SPOT_UV"}, allow_duplicate=True)
    md.request_change(demo, box, "print", "뒷면 1도 추가")
    assert (md.change_requests(demo, box, "print")[0].summary or "").endswith("뒷면 1도 추가")
    md.unconfirm(demo, box, "print", "영업이 다시 정리")
    md.update_item(demo, box, {"back_colors": (box.back_colors or 0) + 1}, allow_duplicate=True)
    assert md.print_source(box) == "requested" and box.print_requested is None


def test_quote_line_basis_and_refresh(demo: Session) -> None:
    box = _box(demo)
    q, ln = _quote(demo)
    assert ln.spec_rev == box.spec_rev and ln.print_basis == "requested"
    assert ln.layout_basis == "confirmed" and sales.stale_reasons(ln) == []
    plates = ln.plates
    md.confirm_print(demo, box, {"front_colors": (box.front_colors or 0) + 1}, "별색 추가")
    why = sales.stale_reasons(ln)
    assert any("사양" in w for w in why) and any("인쇄 사양 요청값 → 확정값" in w for w in why)
    assert any(f"판 수 {plates} → {plates + 1}" in w for w in why)
    assert any("다시 산출해 주세요" in w for w in sales.quote_warnings(demo, q))
    before = ln.tiers[0].plate_cost
    sales.refresh_quote_line(demo, q, ln)
    assert ln.plates == plates + 1 and ln.print_basis == "confirmed"
    assert ln.spec_rev == box.spec_rev and sales.stale_reasons(ln) == []
    assert ln.tiers[0].plate_cost > before


def test_quote_versions_and_compare(demo: Session) -> None:
    q, ln = _quote(demo)
    sales.transition_quote(demo, q, "send")
    (v1,) = sales.quote_versions(demo, q.id)
    assert v1.ver_no == 1 and v1.snapshot["lines"][0]["item"] == BOX
    assert [t["qty"] for t in v1.snapshot["lines"][0]["tiers"]] == [1000, 3000]
    assert not any(r.changed for r in sales.compare_version(q, v1))

    sales.transition_quote(demo, q, "reopen")
    ln.tiers[0].price_override = sales.tier_price(ln.tiers[0]) - D(10)
    rows = sales.compare_version(q, v1)
    changed = [r for r in rows if r.changed]
    (c,) = changed
    assert c.qty == 1000 and c.then is not None and c.now == c.then - 10
    sales.transition_quote(demo, q, "send")
    assert [v.ver_no for v in sales.quote_versions(demo, q.id)] == [2, 1]


def test_web_print_confirm_and_quote(client: TestClient, db: Session) -> None:  # noqa: F811
    assert seed_sales_demo(db)
    box = _box(db)
    # 인쇄 사양 확정은 디자인부 디자인실 화면에서 (12/14). 품목은 상태만 보인다
    page = ok(client, f"/masterdata/items/{box.id}?tab=design")
    assert "디자인 확정 전" in page and f'href="/design/print/{box.id}"' in page
    assert "print-confirm" not in page
    assert box.code in ok(client, "/design/print")
    page = ok(client, f"/design/print/{box.id}")
    assert "인쇄 사양 확정" in page and "디자인 확정 전" in page
    q, ln = _quote(db)
    front = box.front_colors or 0
    r = client.post(
        f"/design/print/{box.id}",
        data={
            "print_method": box.print_method,
            "front_colors": str(front + 1),
            "back_colors": str(box.back_colors or 0),
            "reason": "별색 추가",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303 and box.print_confirmed_at is not None
    assert "요청값과 다르게 확정했어요" in ok(client, f"/design/print/{box.id}")
    assert box.code not in ok(client, "/design/print")  # 확정 전만 보인다
    assert box.code in ok(client, "/design/print?view=all")

    qp = ok(client, f"/sales/quotes/{q.id}")
    assert "다시 산출해 주세요" in qp and f"/lines/{ln.id}/refresh" in qp
    r = client.post(
        f"/sales/quotes/{q.id}/lines/{ln.id}/refresh",
        headers={"HX-Request": "true", "HX-Target": "quote-body"},
    )
    assert r.status_code == 200 and "다시 산출해 주세요" not in r.text

    doc = ok(client, f"/sales/quotes/{q.id}/document")
    price = f"{round(sales.tier_price(ln.tiers[0])):,}"
    assert "견적서" in doc and box.name in doc and price in doc
    assert "판비" not in doc and "구성비" not in doc  # 고객용은 제품 단가 하나

    client.post(f"/sales/quotes/{q.id}/send", follow_redirects=False)
    assert "견적 차수" in ok(client, f"/sales/quotes/{q.id}?step=3")
    assert "1차 단가" in ok(client, f"/sales/quotes/{q.id}/versions/1")
