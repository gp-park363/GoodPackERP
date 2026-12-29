"""견적 안에서 판·제품 넣기 (12/26 B): 기준정보 화면으로 가지 않는다.

- [+ 새 판 (새 제품)]: 계산에 필요한 칸만(제품명·박스 규격 + 판 정보). 견적품·견적 판으로
- 판 카드 [+ 제품]: 그 견적 판에 앉힌다(합판) · [판 사양 고치기]: 카드 안에서 저장하고 다시 계산
- [사양 바꾸기]: 기존 제품의 칸을 채운 양식 → 견적품(리비전 후보), 새 독판
- 넣기 검색 하나: 판이면 판째로, 제품이면 그 제품의 판으로
"""

import pytest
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


def _item(db: Session, code: str) -> Item:
    it = db.scalar(select(Item).where(Item.code == code))
    assert it is not None
    return it


def _quote(db: Session) -> Quote:
    assert seed_sales_demo(db)
    return sales.create_quote(db, {"customer_id": _item(db, BOX).customer_id})
