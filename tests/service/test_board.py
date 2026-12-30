"""게시판 (12/25): 모든 부서 공통 소통 채널, 승인 요청은 게시판 글에서 승인·반려."""

from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core.auth.models import AppUser
from app.core.auth.service import create_user
from app.core.notify import Notification
from app.domain.board import service as board
from app.domain.board.models import BoardPost
from app.domain.production import changes
from app.domain.sales.demo import seed_sales_demo
from tests.service.test_masterdata_web import client, login_as, ok  # noqa: F401  같은 픽스처
from tests.service.test_release import BOX, _line, _released

pytestmark = pytest.mark.db


def _to(db: Session, kind: str) -> set[int]:
    return set(db.scalars(select(Notification.recipient_user_id).where(Notification.kind == kind)))


def test_post_reply_close(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    assert seed_sales_demo(db)
    o, job = _released(db)
    designer = create_user(db, "bd-design", "디자인", "test-password-1", roles=("design",))
    planner = create_user(db, "bd-plan", "생산관리", "test-password-1", roles=("planning",))
    # 발주서를 대상으로 디자인에 문의 → 디자인만 알림
    page = ok(client, f"/board/new?entity=sales_order&entity_id={o.id}&category=change")
    assert o.code in page and 'value="change" checked' in page
    r = client.post(
        "/board/new",
        data={
            "category": "question",
            "title": "로고 위치 확인",
            "body": "고객이 로고를 위로",
            "entity": "sales_order",
            "entity_id": str(o.id),
            "depts": ["design"],
        },
        files=[("attachments", ("memo.txt", b"hello", "text/plain"))],
        follow_redirects=False,
    )
    assert r.status_code == 303
    post = db.scalar(select(BoardPost).where(BoardPost.title == "로고 위치 확인"))
    assert post is not None and post.entity_label and o.code in post.entity_label
    assert post.status == "open" and post.depts == ["design"] and len(post.files) == 1
    to = _to(db, "board.post")
    assert designer.id in to and planner.id not in to

    # 목록: 디자인의 「내 부서」에 보이고 생산관리에는 안 보인다. 전체에는 보인다
    assert board.listing(db, designer.id, board.Filter(view="mine")) == [post]
    assert post not in board.listing(db, planner.id, board.Filter(view="mine"))
    assert post in board.listing(db, planner.id, board.Filter(view="all", q="로고"))
    assert "로고 위치 확인" in ok(client, "/board?view=all")
    # 발주서 화면 게시판 (Job에 걸린 글도 함께)
    board.create_post(db, category="share", title="Job 메모", entity="job", entity_id=job.id)
    tab = ok(client, f"/sales/orders/{o.id}?tab=activity")
    assert "로고 위치 확인" in tab and "Job 메모" in tab
    detail = ok(client, f"/board/{post.id}")
    assert "고객이 로고를 위로" in detail and "memo.txt" in detail and "/board/files/" in detail

    # 답글 → 쓴 사람에게 알림, 답글이 달리면 글은 못 고친다
    sales = login_as(("design",), make_user)
    r = sales.post(
        f"/board/{post.id}/reply", data={"body": "위로 옮길게요"}, follow_redirects=False
    )
    assert r.status_code == 303 and "위로 옮길게요" in ok(client, f"/board/{post.id}")
    assert post.created_by in _to(db, "board.reply")
    assert not board.can_edit(post, post.created_by)
    # 받는 부서(디자인)가 완료로 닫는다
    r = sales.post(f"/board/{post.id}/status", data={"status": "done", "note": "반영"})
    assert post.status == "done" and post.replies[-1].kind == "system"
    # 받는 부서도 쓴 사람도 아니면 못 닫는다
    other = board.create_post(db, category="question", title="출하 문의", depts=["shipping"])
    r = sales.post(f"/board/{other.id}/status", data={"status": "done"})
    assert r.status_code >= 400 and other.status == "open"


def test_change_request_on_board(client: TestClient, db: Session) -> None:  # noqa: F811
    """승인 요청 → 게시판 변경 요청 글이 생기고, 그 글에서 승인하면 반영되고 글이 닫힌다 (Q2)."""
    assert seed_sales_demo(db)
    create_user(db, "bd-appr", "생산리더", "test-password-1", roles=("planning", "production_lead"))
    o, _job = _released(db)
    box = _line(o, BOX)
    old = box.qty
    client.post(
        f"/sales/orders/{o.id}/lines/{box.id}",
        data={"qty": str(old + 300), "change_reason": "고객 추가 주문"},
    )
    (cr,) = changes.pending(db, order_id=o.id)
    post = db.scalar(select(BoardPost).where(BoardPost.change_request_id == cr.id))
    assert post is not None and post.category == "change" and post.depts == ["planning"]
    assert post.entity == "sales_order" and post.entity_id == o.id and "수량 변경" in post.title
    # 알림은 승인할 사람에게 한 번 (게시판 글로 연다)
    n = db.scalar(select(Notification).where(Notification.kind == "production.change_request"))
    assert n is not None and n.link == f"/board/change/{cr.id}"
    assert not db.scalars(  # 이 글로는 게시판 알림을 따로 보내지 않는다
        select(Notification).where(
            Notification.kind == "board.post", Notification.entity_id == post.id
        )
    ).all()
    r = client.get(f"/board/change/{cr.id}", follow_redirects=False)
    assert r.headers["location"] == f"/board/{post.id}"
    # 예전 목록 주소는 게시판으로
    r = client.get("/production/changes", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/board")

    page = ok(client, f"/board/{post.id}")
    assert "승인 요청" in page and 'value="approve"' in page and cr.summary in page
    r = client.post(
        f"/board/{post.id}/decide",
        data={"action": "approve", "note": "확인"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and cr.status == "approved" and box.qty == old + 300
    assert post.status == "done" and post.replies[-1].body.startswith("승인 · 확인")
    # 닫힌 승인 요청 글은 다시 열지 않는다
    assert client.post(f"/board/{post.id}/status", data={"status": "open"}).status_code >= 400
