"""견적 단계 진행 (12/15): ① 고객 → ② 제품·판 구성 → ③ 계산(제출) → ④ 디자인 의뢰 → ⑤ 수주."""

import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.domain.masterdata.models import Item
from app.domain.sales import service as sales
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Quote, SalesOrder
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db
BOX = "F001050002300"
HX = {"HX-Request": "true", "HX-Target": "quote-body"}


def _current(page: str) -> str:
    m = re.search(
        r'class="step is-current"[^>]*aria-current="step"[^>]*>\s*'
        r'<span class="step-no">\d</span>([^<]+)<',
        page,
    )
    assert m, "지금 단계 표시가 없어요"
    return m.group(1).strip()


def test_quote_steps_flow(client: TestClient, db: Session) -> None:  # noqa: F811
    assert seed_sales_demo(db)
    cust = db.scalar(select(Quote)).customer  # type: ignore[union-attr]
    page = ok(client, "/sales/quotes/new")
    assert "견적 단계" in page and "만들고 다음" in page and 'name="default_tiers"' in page
    # 수량 구간이 틀리면 그 칸에 오류
    r = client.post("/sales/quotes/new", data={"customer_id": cust.code, "default_tiers": "abc"})
    assert r.status_code == 422 and "수량 구간" in r.text
    r = client.post(
        "/sales/quotes/new",
        data={"customer_id": cust.code, "default_tiers": "2000/4000"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and "step=2" in r.headers["location"]
    qid = int(re.search(r"/sales/quotes/(\d+)", r.headers["location"]).group(1))  # type: ignore[union-attr]
    q = db.get(Quote, qid)
    assert q is not None and q.default_tiers == "2,000 / 4,000"

    # 제품이 없으면 ② 제품·판 구성가 열린다
    assert _current(ok(client, f"/sales/quotes/{qid}")) == "제품·판 구성"
    # ① 고객: 저장하면 ②로
    page = ok(client, f"/sales/quotes/{qid}?step=1")
    assert _current(page) == "고객" and "저장하고 다음" in page
    r = client.post(
        f"/sales/quotes/{qid}",
        data={"default_tiers": "2,000 / 4,000", "margin_rate": "20"},
        headers=HX,
    )
    assert r.status_code == 200 and _current(r.text) == "제품·판 구성"

    # ② 기존 제품 넣기: 견적의 수량 구간 기본값으로
    r = client.post(f"/sales/quotes/{qid}/lines", data={"item_id": BOX}, headers=HX)
    assert r.status_code == 200 and _current(r.text) == "제품·판 구성"
    db.refresh(q)
    ln = q.lines[0]
    assert [t.qty for t in ln.tiers] == [2000, 4000]
    assert 'value="2,000 / 4,000"' in r.text
    # 계산하기 → ③
    r = client.post(
        f"/sales/quotes/{qid}/compose",
        data={
            f"up-{ln.id}": str(ln.up),
            f"grp-{ln.id}": "",
            f"tiers-{ln.id}": "2,000 / 4,000, 6,000",
        },
        headers=HX,
    )
    assert r.status_code == 200 and _current(r.text) == "계산"
    assert [t.qty for t in ln.tiers] == [2000, 4000, 6000]
    assert "제출하고 다음" in r.text and "고객용 견적서" in r.text
    # 제품이 있는 작성 견적은 ③ 계산이 열린다
    assert _current(ok(client, f"/sales/quotes/{qid}")) == "계산"
    # 목록에도 할 단계
    assert "③ 계산" in ok(client, "/sales/quotes")

    # 제출 → ④ 디자인 의뢰 (건너뛸 수 있다)
    r = client.post(f"/sales/quotes/{qid}/send", follow_redirects=False)
    assert r.status_code == 303 and "step=4" in r.headers["location"]
    page = ok(client, f"/sales/quotes/{qid}")
    assert _current(page) == "디자인·목형 의뢰" and "건너뛰기" in page
    assert sales.quote_steps_done(q, False) == {1, 2, 3}

    # ⑤ 수주: 수량 구간을 골라 수주로
    page = ok(client, f"/sales/quotes/{qid}?step=5")
    assert _current(page) == "수주" and f'name="tier-{ln.id}"' in page
    r = client.post(
        f"/sales/quotes/{qid}/convert",
        data={f"tier-{ln.id}": str(ln.tiers[0].id)},
        follow_redirects=False,
    )
    assert r.status_code == 303
    order = db.scalar(select(SalesOrder).where(SalesOrder.quote_id == qid))
    assert order is not None
    page = ok(client, f"/sales/quotes/{qid}")
    assert _current(page) == "수주" and order.code in page and "이 견적으로 만든 수주" in page


def test_quote_step_pages_read_only(client: TestClient, db: Session) -> None:  # noqa: F811
    """제출한 견적은 단계마다 보기만 (② 표는 글자로)."""
    assert seed_sales_demo(db)
    q = sales.create_quote(db, {"customer_id": db.scalar(select(Quote)).customer_id})  # type: ignore[union-attr]
    box = db.scalar(select(Item).where(Item.code == BOX))
    assert box is not None
    sales.add_quote_line(db, q, box.id)
    sales.transition_quote(db, q, "send")
    for n in (1, 2, 3, 4, 5):
        page = ok(client, f"/sales/quotes/{q.id}?step={n}")
        assert "계산하기" not in page and 'name="grp-' not in page
    assert "다시 작성" in ok(client, f"/sales/quotes/{q.id}")
