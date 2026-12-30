"""진행 기록 공통 (12/15): 견적·의뢰·디자인·고객 발주·Job·발주·외주·출하에 '시간·작성자·내용·파일'.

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
from app.domain.board.models import BoardPost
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
    assert r.status_code == 303 and r.headers["location"].endswith("msg=board_posted#board")
    # 12/28 게시판 통합: 사람이 남기는 글은 그 문서의 게시판 (진행 글), 기록 탭은 상태·컨펌만
    post = db.scalar(select(BoardPost).where(BoardPost.entity == "quote"))
    assert post is not None and (post.category, post.status) == ("progress", "info")
    assert post.entity_id == q.id and post.title == "고객이 단가 다시 물어봄"
    assert [lg for lg in q.logs if lg.kind == "note"] == []
    page = ok(client, f"/sales/quotes/{q.id}")
    assert 'id="activity"' in page and 'id="board"' in page and 'id="records"' in page
    assert "고객이 단가 다시 물어봄" in page and "memo.txt" in page
    assert 'action="/board/quick"' in page and f'name="entity_id" value="{q.id}"' in page
    assert f"/board/new?entity=quote&amp;entity_id={q.id}" in page
    bf = post.files[0]
    assert client.get(f"/board/files/{bf.id}").status_code == 200

    # 고객 발주: 게시판·기록 탭
    o = db.scalars(select(SalesOrder)).first()
    assert o is not None
    page = ok(client, f"/sales/orders/{o.id}?tab=activity")
    assert "게시판" in page and f"/board/new?entity=sales_order&amp;entity_id={o.id}" in page
    r = client.post(
        f"/activity/sales_order/{o.id}",
        data={"content": "납기 하루 당김 요청", "next": f"/sales/orders/{o.id}?tab=activity"},
        follow_redirects=False,
    )
    assert "tab=activity&msg=board_posted" in r.headers["location"]
    assert "납기 하루 당김 요청" in ok(client, f"/sales/orders/{o.id}?tab=activity")

    # 볼 수 없는 문서에는 못 쓰고, 없는 문서 종류는 404
    nobody = login_as((), make_user)
    assert nobody.post(f"/activity/quote/{q.id}", data={"content": "x"}).status_code == 403
    # 게시판 바로 쓰기는 사내 누구나 (12/28 결정), 받는 부서를 고르면 알림
    r = nobody.post(
        "/board/quick",
        data={
            "entity": "quote",
            "entity_id": str(q.id),
            "content": "현장 문의: 칼선 확인 부탁\n자세한 내용",
            "depts": ["sales"],
            "next": f"/sales/quotes/{q.id}",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303 and "msg=board_posted" in r.headers["location"]
    p2 = db.scalars(
        select(BoardPost).where(BoardPost.entity == "quote").order_by(BoardPost.id.desc())
    ).first()
    assert p2 is not None and p2.title == "현장 문의: 칼선 확인 부탁"
    assert p2.body == "현장 문의: 칼선 확인 부탁\n자세한 내용" and p2.depts == ["sales"]
    assert (
        nobody.post("/board/quick", data={"entity": "quote", "entity_id": str(q.id)}).status_code
        == 422
    )
    assert client.post("/activity/item/1", data={"content": "x"}).status_code == 404
