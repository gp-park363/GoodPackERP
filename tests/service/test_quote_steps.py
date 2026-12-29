"""견적 단계 진행 (12/15): ① 고객 → ② 판·제품 → ③ 계산(제출) → ④ 디자인 의뢰 → ⑤ 수주."""

import json
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.domain.masterdata.models import Item
from app.domain.sales import service as sales
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Quote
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
        assert "계산하기" not in page and 'name="up-' not in page
    assert "다시 작성" in ok(client, f"/sales/quotes/{q.id}")


def test_quote_views_and_calc_save(client: TestClient, db: Session) -> None:  # noqa: F811
    """단계 탭 하나(한 화면·좌우 2단 없앰) + ③ 계산 [저장] 한 번 = 견적 단가 + 준비비 (12/26)."""
    from app.domain.sales import prep

    assert seed_sales_demo(db)
    q = sales.create_quote(db, {"customer_id": db.scalar(select(Quote)).customer_id})  # type: ignore[union-attr]
    box = db.scalar(select(Item).where(Item.code == BOX))
    assert box is not None
    ln = sales.add_quote_line(db, q, box.id)
    db.flush()
    # 보기는 단계 탭 하나
    page = ok(client, f"/sales/quotes/{q.id}?step=3")
    assert 'class="step is-current"' in page and 'id="q-calc"' in page
    assert "q-stack" not in page and "q-split" not in page and "좌우 2단" not in page
    # [저장] 한 번
    t = ln.tiers[0]
    r = client.post(
        f"/sales/quotes/{q.id}/calc",
        data={
            f"price-{t.id}": "1,234",
            f"l{ln.id}_prep_rows": "1",
            f"l{ln.id}_prep_kind": ["sample", "design"],
            f"l{ln.id}_prep_amount": ["30000", "50000"],
            f"l{ln.id}_prep_billing": "separate",
        },
        headers=HX,
    )
    assert r.status_code == 200, r.text
    db.expire_all()
    assert t.price_override == 1234
    assert prep.fees(ln) == {"sample": 30000, "design": 50000} and ln.prep_manual
    # 같은 항목 두 줄은 막는다 (이름으로 알린다)
    r = client.post(
        f"/sales/quotes/{q.id}/calc",
        data={
            f"l{ln.id}_prep_rows": "1",
            f"l{ln.id}_prep_kind": ["sample", "sample"],
            f"l{ln.id}_prep_amount": ["1", "2"],
        },
        headers=HX,
    )
    toast = json.loads(r.headers.get("HX-Trigger", "{}")).get("toast", {}).get("message", "")
    assert r.status_code == 422 and "샘플비" in toast
    # 단가 칸을 비우면 산출 단가로
    r = client.post(f"/sales/quotes/{q.id}/calc", data={f"price-{t.id}": ""}, headers=HX)
    db.expire_all()
    assert r.status_code == 200 and t.price_override is None
    # 고객용 견적서: 패널에서는 틀 없이 본문만
    page = client.get(f"/sales/quotes/{q.id}/document", headers={"X-GP-Frame": "panel"}).text
    assert "<html" not in page and "새 창에서 열기" in page
