"""진행 기록 공통 (12/15): 견적·의뢰·디자인·수주·Job·발주·외주·출하에 '시간·작성자·내용·파일'.

상태가 바뀌면 저절로 한 줄, 사람은 문서 화면 아래 카드에서 메모·파일을 남긴다.
"""

from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core import activity
from app.core.auth.models import AppUser
from app.core.errors import BusinessError
from app.domain.masterdata.models import Item
from app.domain.sales import service as svc
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import SalesOrder
from tests.service.test_masterdata_web import client, login_as, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db
BOX = "F001050002300"


def _quote(db: Session):
    box = db.scalar(select(Item).where(Item.code == BOX))
    assert box is not None
    q = svc.create_quote(db, {"customer_id": box.customer_id})
    svc.add_quote_line(db, q, box.id, tiers="1000")
    return q


def test_status_change_logs_itself(client: TestClient, db: Session) -> None:  # noqa: F811
    q = _quote(db)
    assert q.logs == []
    svc.transition_quote(db, q, "send")
    db.flush()
    assert [(lg.kind, lg.content) for lg in q.logs] == [("status", "상태: 작성 → 제출")]
    db.flush()  # 바뀐 게 없으면 더 남지 않는다
    assert len(q.logs) == 1
    with pytest.raises(BusinessError, match="기록할 내용"):
        activity.add(db, q, "  ")


def test_write_note_on_documents(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    seed_sales_demo(db)
    q = _quote(db)
    r = client.post(
        f"/activity/quote/{q.id}",
        data={"content": "고객이 단가 다시 물어봄", "next": f"/sales/quotes/{q.id}"},
        files={"file": ("memo.txt", b"hello", "text/plain")},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"].endswith("msg=activity_log#activity")
    page = ok(client, f"/sales/quotes/{q.id}")
    assert 'id="activity"' in page and "고객이 단가 다시 물어봄" in page and "memo.txt" in page
    # 12/25 (게시판 Q1): 메모 입력은 게시판 글쓰기로. 지난 메모는 진행 기록에 그대로 보인다
    assert f'action="/activity/quote/{q.id}"' not in page
    assert f"/board/new?entity=quote&amp;entity_id={q.id}" in page
    log = q.logs[0]
    assert log.author is not None and log.author.name in page
    assert client.get(f"/activity/files/{log.id}").status_code == 200

    # 수주: '진행 기록' 탭
    o = db.scalars(select(SalesOrder)).first()
    assert o is not None
    page = ok(client, f"/sales/orders/{o.id}?tab=activity")
    assert "진행 기록" in page and f"/board/new?entity=sales_order&amp;entity_id={o.id}" in page
    r = client.post(
        f"/activity/sales_order/{o.id}",
        data={"content": "납기 하루 당김 요청", "next": f"/sales/orders/{o.id}?tab=activity"},
        follow_redirects=False,
    )
    assert "tab=activity&msg=activity_log" in r.headers["location"]
    assert "납기 하루 당김 요청" in ok(client, f"/sales/orders/{o.id}?tab=activity")

    # 볼 수 없는 문서에는 못 쓰고, 없는 문서 종류는 404
    nobody = login_as((), make_user)
    assert nobody.post(f"/activity/quote/{q.id}", data={"content": "x"}).status_code == 403
    assert nobody.get(f"/activity/files/{log.id}").status_code == 403
    assert client.post("/activity/item/1", data={"content": "x"}).status_code == 404
