"""견적 화면 (12/29 흐름 개편 2단계): 등록 → 견적 시트 → 제출 → 확정 → 견적서."""

import io
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core.errors import BusinessError
from app.domain.masterdata import dielines
from app.domain.masterdata.models import Customer, Item
from app.domain.sales import quote_sheet as qs
from app.domain.sales import service as sales_svc
from app.domain.sales.models import Quote
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처
from tests.service.test_product_form import _form_data

pytestmark = pytest.mark.db


def _register(c: TestClient, db: Session, *, dieline: bool = True) -> Quote:
    cust = db.scalar(select(Customer).where(Customer.code == "00105"))
    assert cust is not None
    page = ok(c, "/sales/quotes/new")
    assert "견적 등록" in page and "칼선 의뢰 함께" in page and "삼면접착형" in page
    # 수량 구간 칸 셋 (처음 값 = 설정 기본값), 원지·원단 고르기 두 칸
    assert 'name="tier-3" value="10,000"' in page and 'name="tier-2" value="5,000"' in page
    assert 'name="box-n1-paper_item_id"' in page and 'name="box-n1-board_item_id"' in page
    data = {
        "customer_id": cust.code,
        "tier-1": "1,000",
        "tier-2": "3,000",
        "tier-3": "",
        "box-n1-name": "선물 상자",
        "box-n1-box_type": "BT02",
        "box-n1-paper_item_id": "PMNL350",
        "box-n1-length": "200",
        "box-n1-width": "150",
        "box-n1-height": "80",
        "box-n2-name": "속 상자",
        "box-x1-name": "",  # 빈 줄
    }
    if dieline:
        data |= {"with_dieline": "1", "die-title": "선물 세트", "die-note": "두 박스"}
    r = c.post(
        "/sales/quotes/new",
        data=data,
        files=[("files", ("illust.ai", io.BytesIO(b"AI"), "application/postscript"))],
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text[:500]
    q = db.scalars(select(Quote).order_by(Quote.id.desc())).first()
    assert q is not None and r.headers["location"].startswith(f"/sales/quotes/{q.id}")
    return q


def test_register_and_sheet(client: TestClient, db: Session) -> None:  # noqa: F811
    q = _register(client, db)
    assert [b.item.name for b in q.boxes] == ["선물 상자", "속 상자"]
    assert q.boxes[0].item.box_type == "BT02"
    ds = dielines.of_quote(db, q.id)
    assert ds is not None and ds.name == "선물 세트" and len(ds.boxes) == 2
    (f,) = qs.files(db, q)
    assert f.file.original_name == "illust.ai"
    page = ok(client, f"/sales/quotes/{q.id}")
    for t in ("견적 시트", "선물 상자", "속 상자", ds.code, "illust.ai", "+ 새 안", "맞뚜껑"):
        assert t in page, t
    r = client.get(f"/sales/quotes/{q.id}/files/{f.id}")
    assert r.status_code == 200 and r.content == b"AI"

    # 박스 고치기 + 새 줄 더하기: 화면 아래 [저장] 하나 (12/30 탭·저장 하나)
    save = f"/sales/quotes/{q.id}/save"
    gift, inner = q.boxes
    page = ok(client, f"/sales/quotes/{q.id}?tab=boxes")
    for t in ("기본 정보", "박스 · 칼선", "견적 시트", "data-foot-save"):
        assert t in page, t
    data = _form_data(page, save)
    assert data["tab"] == "boxes"
    r = client.post(
        save,
        data={**data, f"box-{gift.id}-height": "90", "box-new1-name": "띠지"},
        files=[("files", ("photo.jpg", io.BytesIO(b"JPG"), "image/jpeg"))],
        headers={"HX-Request": "true", "HX-Target": "quote-sheet"},
    )
    assert r.status_code == 200, r.text[:300]
    assert json.loads(r.headers["HX-Trigger"])["toast"]["message"] == "저장했어요"
    assert 'value="boxes"' in r.text  # 저장해도 보던 탭 그대로
    db.refresh(q)
    assert gift.item.height == 90 and [b.item.name for b in q.boxes][-1] == "띠지"
    assert sorted(f.file.original_name for f in qs.files(db, q)) == ["illust.ai", "photo.jpg"]

    # 안 더하기 → 저장(원지·시트·인쇄·조) → 복사 → 다른 칸 표시
    r = client.post(
        f"/sales/quotes/{q.id}/options", headers={"HX-Request": "true", "HX-Target": "quote-sheet"}
    )
    assert r.status_code == 200 and "안 1" in r.text
    a = q.options[0]
    paper = db.scalar(select(Item).where(Item.code == "PMNL350"))
    pa = f"o{a.id}-"
    form = {
        "name": "합판",
        "production_type": "paper",
        "sheet_item": paper.code,
        "sheet_price": "0",
        "sheet_length": "788",
        "sheet_width": "545",
        "print_method": "offset",
        "front_colors": "4",
        "note": "기본 사양",
        f"up-{gift.item_id}": "2",
        f"up-{inner.item_id}": "4",
        f"up-{q.boxes[2].item_id}": "0",
    }
    data = _form_data(ok(client, f"/sales/quotes/{q.id}"), save)
    r = client.post(save, data={**data, **{pa + k: v for k, v in form.items()}})
    assert r.status_code == 200, r.text[:300]
    db.refresh(a)
    assert a.name == "합판" and a.sheet_item_id == paper.id and a.sheet_price > 0
    assert a.processes and len(a.boxes) == 2 and all(ob.tiers for ob in a.boxes)
    client.post(f"/sales/quotes/{q.id}/options", data={"copy_from": str(a.id)})
    db.refresh(q)
    b = q.options[1]
    data = _form_data(ok(client, f"/sales/quotes/{q.id}"), save)
    assert data[f"o{b.id}-note"] == "기본 사양"  # 복사한 안의 칸
    assert "spare_sheets" not in "".join(data)  # 여분 시트는 견적에서 뺌 (12/30)
    tier = a.boxes[0].tiers[0]
    r = client.post(
        save,
        data={
            **data,
            f"o{b.id}-name": "합판 운송비 7만",
            f"o{b.id}-freight": "70,000",
            f"t-{tier.id}-price": "123",  # 조정 단가도 같은 [저장]으로
        },
    )
    assert r.status_code == 200
    db.refresh(b)
    assert b.freight == 70000 and qs.differs(a, b) == {"freight"}
    assert tier.price_override == 123
    page = ok(client, f"/sales/quotes/{q.id}")
    assert "is-diff" in page and "기준 안" in page
    assert f"o{a.id}-freight" in page and "별도 청구" in page and "공정비" in page

    # 띠지는 안에 없어 확정할 수 없다 → 빼고 확정
    client.post(f"/sales/quotes/{q.id}/boxes/{q.boxes[2].id}/delete")
    db.refresh(q)
    assert len(q.boxes) == 2
    r = client.post(f"/sales/quotes/{q.id}/send", follow_redirects=False)
    assert r.status_code == 303 and q.status == "sent"
    page = ok(client, f"/sales/quotes/{q.id}/confirm")
    assert "견적 확정" in page and f"pick-{a.id}" in page
    # 수량을 넣으면 적용 단가·금액 (12/30): 구간에 있으면 그 단가, 없으면 그 수량으로 계산
    r = client.get(
        f"/sales/quotes/{q.id}/confirm/prices",
        params={"o": b.id, f"qty-{gift.item_id}": 1000, f"qty-{inner.item_id}": 2000},
    )
    got = r.json()
    g = got["items"][str(gift.item_id)]
    assert (
        g["price"] == float(qs.tier_price(b.boxes[0].tiers[0])) and g["amount"] == g["price"] * 1000
    )
    assert got["items"][str(inner.item_id)]["price"] > 0
    assert got["total"] == g["amount"] + got["items"][str(inner.item_id)]["amount"]
    r = client.post(
        f"/sales/quotes/{q.id}/confirm",
        data={
            f"pick-{b.id}": "1",
            f"qty-{b.id}-{gift.item_id}": "1000",
            f"qty-{b.id}-{inner.item_id}": "2000",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    db.refresh(q)
    assert q.status == "confirmed" and b.chosen and not a.chosen
    page = ok(client, f"/sales/quotes/{q.id}")
    assert "확정 단가" in page and "고객 발주로 전환" in page
    doc = ok(client, f"/sales/quotes/{q.id}/document")
    assert "합판 운송비 7만" in doc and '<h3 class="mt-16">합판 <' not in doc  # 고른 안만
    assert "두 박스" not in doc  # 칼선 요청 내용은 견적 비고가 아니다
    # 고객 발주 전환은 3a에서 (옛 전환 길은 없앰)
    with pytest.raises(BusinessError, match="다음 개발 단계"):
        sales_svc.quote_to_order(db, q, {})


def test_later_dieline_and_die_request_page(client: TestClient, db: Session) -> None:  # noqa: F811
    q = _register(client, db, dieline=False)
    assert dielines.of_quote(db, q.id) is None
    page = ok(client, f"/sales/quotes/{q.id}")
    assert "아직 의뢰하지 않았어요" in page and f'action="/sales/quotes/{q.id}/dieline"' in page
    page = ok(client, f"/sales/requests/die/new?quote={q.id}")
    assert 'name="item"' in page and "선물 상자" in page
    r = client.post(
        f"/sales/quotes/{q.id}/dieline",
        data={"title": "", "note": "나중에"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    ds = dielines.of_quote(db, q.id)
    assert ds is not None and ds.name == "선물 상자 외 1개"
