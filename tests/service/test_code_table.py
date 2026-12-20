"""코드표: 종류를 골라 표에서 추가·수정·빼기 (12/15)."""

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.masterdata.models import CodeValue, Item
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db
HX = {"HX-Request": "true", "HX-Target": "code-table"}


def _toast(r: Any) -> str:
    return json.loads(r.headers["HX-Trigger"])["toast"]["message"]


def test_code_table_by_type(client: TestClient, db: Session) -> None:  # noqa: F811
    page = ok(client, "/masterdata/codes?type=flute")
    assert "골유형 코드 추가" in page and 'hx-post="/masterdata/codes/flute/rows"' in page
    part = client.get("/masterdata/codes?type=a_category", headers=HX)
    assert part.status_code == 200 and "부속품 분류 코드 추가" in part.text
    assert "<html" not in part.text  # 표만 다시 그린다

    base = "/masterdata/codes/a_category/rows"
    r = client.post(base, data={"code": "zz9", "name": "시험 분류", "sort_order": "5"}, headers=HX)
    assert r.status_code == 200 and _toast(r) == "코드 ZZ9을(를) 추가했어요"  # 대문자로
    cv = db.get(CodeValue, ("a_category", "ZZ9"))
    assert cv is not None and cv.name == "시험 분류" and cv.sort_order == 5
    r = client.post(base, data={"code": "ZZ9", "name": "또"}, headers=HX)
    assert r.status_code == 422 and "이미 있어요" in _toast(r)
    r = client.post(base, data={"code": "한글", "name": "x"}, headers=HX)
    assert r.status_code == 422 and "영문 대문자" in _toast(r)

    r = client.post(
        f"{base}/ZZ9", data={"name": "바꾼 분류", "sort_order": "7", "note": "메모"}, headers=HX
    )
    db.refresh(cv)
    assert r.status_code == 200 and cv.name == "바꾼 분류" and cv.sort_order == 7
    assert cv.note == "메모" and cv.is_active is False  # 사용 체크 없으면 끈다

    r = client.post(f"{base}/ZZ9/delete", headers=HX)
    assert r.status_code == 200 and _toast(r) == "코드 ZZ9을(를) 뺐어요"
    assert db.scalar(select(CodeValue).where(CodeValue.code == "ZZ9")) is None


def test_code_in_use_cannot_be_deleted(client: TestClient, db: Session) -> None:  # noqa: F811
    used = db.scalar(select(Item.paper_type).where(Item.paper_type.is_not(None)))
    assert used
    r = client.post(f"/masterdata/codes/paper_type/rows/{used}/delete", headers=HX)
    assert r.status_code == 422 and "뺄 수 없어요" in _toast(r)
    assert db.get(CodeValue, ("paper_type", used)) is not None
    # 엑셀 일괄 등록 화면은 그대로 열린다 (주소가 겹치지 않는다)
    ok(client, "/masterdata/codes/import")
