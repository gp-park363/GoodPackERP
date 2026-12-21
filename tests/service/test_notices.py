"""받은 알림 (12/21): 본인·그 협력사 것만, 열면 읽음, 모두 읽음, 새 알림 확인, 보관 기간."""

from collections.abc import Callable, Iterator
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, or_, select, update
from sqlalchemy.orm import Session

from app.core import clock, notify
from app.core.auth.models import AppUser, UserSession
from app.core.db import SessionLocal
from app.core.notify import Notification
from app.web.erp.main import app as erp_app
from app.web.portal.main import app as portal_app
from tests.service.test_me import signed_in

pytestmark = pytest.mark.db


@pytest.fixture
def send() -> Iterator[Callable[..., int]]:
    """커밋된 알림을 만들고 테스트 뒤 지운다 (받는 사람 기준)."""
    ids: list[int] = []

    def make(to: AppUser, title: str, link: str | None = None) -> int:
        with SessionLocal.begin() as s:
            partners = [to.partner_id] if to.partner_id else []
            users = [] if partners else [to.id]
            (n,) = notify.notify(s, "test", title, link=link, user_ids=users, partner_ids=partners)
            s.flush()
            ids.append(n.id)
            return n.id

    yield make
    with SessionLocal.begin() as s:
        s.execute(delete(Notification).where(Notification.id.in_(ids)))


def poll(c: TestClient, after: int | None = None) -> dict:
    r = c.get("/notifications/poll", params={} if after is None else {"after": after})
    assert r.status_code == 200
    return r.json()


def test_open_marks_read_and_goes_to_link(
    make_user: Callable[..., AppUser], send: Callable[..., int]
) -> None:
    me, other = make_user(), make_user()
    n = send(me, "<b>납기 확정 필요</b>", "/sales/orders/1")
    mine, theirs = signed_in(erp_app, me), signed_in(erp_app, other)

    page = mine.get("/notifications").text
    assert "&lt;b&gt;납기 확정 필요" in page and "안 읽음 1건" in page
    assert "납기 확정 필요" not in theirs.get("/notifications?show=all").text
    assert theirs.get(f"/notifications/{n}/open", follow_redirects=False).status_code == 404
    assert poll(mine)["unread"] == 1  # 남이 열어도 읽음이 되지 않는다

    r = mine.get(f"/notifications/{n}/open", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/sales/orders/1"
    assert poll(mine)["unread"] == 0
    assert "납기 확정 필요" not in mine.get("/notifications").text
    assert "납기 확정 필요" in mine.get("/notifications?show=all").text


def test_read_all_keeps_what_came_later(
    make_user: Callable[..., AppUser], send: Callable[..., int]
) -> None:
    me, other = make_user(), make_user()
    c = signed_in(erp_app, me)
    send(me, "첫째")
    seen = send(me, "둘째")
    send(other, "남의 것")
    late = send(me, "셋째")
    r = c.post("/notifications/read-all", data={"up_to": seen}, follow_redirects=False)
    assert r.status_code == 303
    assert poll(c) == {"unread": 1, "last": late, "fresh": 0, "id": None, "title": None}
    got = poll(c, after=seen)
    assert (got["fresh"], got["id"], got["title"]) == (1, late, "셋째")
    assert poll(c, after=late)["fresh"] == 0
    assert poll(signed_in(erp_app, other))["unread"] == 1


def test_poll_does_not_keep_session_alive(make_user: Callable[..., AppUser]) -> None:
    me = make_user()
    c = signed_in(erp_app, me)
    old = clock.now() - timedelta(minutes=30)
    mine = UserSession.user_id == me.id
    with SessionLocal.begin() as s:
        s.execute(update(UserSession).where(mine).values(last_seen_at=old))
    poll(c)
    with SessionLocal() as s:
        assert s.scalar(select(UserSession.last_seen_at).where(mine)) == old
    c.get("/notifications")
    with SessionLocal() as s:
        last = s.scalar(select(UserSession.last_seen_at).where(mine))
        assert last is not None and last > old
    # 로그인이 끝나면 이동 없이 401만 (작성 중인 화면을 건드리지 않는다)
    r = TestClient(erp_app).get("/notifications/poll", follow_redirects=False)
    assert r.status_code == 401 and "location" not in r.headers


def test_portal_shows_own_company_and_permitted(
    make_user: Callable[..., AppUser], send: Callable[..., int]
) -> None:
    supplier = make_user(roles=("partner_work",), partner=True)
    other = make_user(roles=("partner_work",), partner=True)
    n = send(supplier, "발주 취소 PO-1", "/po/1")
    c = signed_in(portal_app, supplier)
    page = c.get("/").text
    assert "새 알림 1건" in page and "발주 취소 PO-1" in page
    assert "PO-1" not in signed_in(portal_app, other).get("/").text
    r = c.post("/notifications/read-all", data={"up_to": n + 1}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/?")
    assert "새 알림" not in c.get("/").text
    # 정산만 보는 사람에게는 열 수 없는 발주·외주 알림을 보이지 않는다
    payer = make_user(roles=("partner_settlement",), partner=True)
    for link in ("/po/1", "/os/1", "/"):
        send(payer, "작업 알림", link)
    assert poll(signed_in(portal_app, payer))["unread"] == 0


def test_purge_only_old_read(db: Session) -> None:
    rows = notify.notify(db, "x", "t", user_ids=[1, 2, 3])
    rows[0].read_at = clock.now() - timedelta(days=91)
    rows[1].read_at = clock.now() - timedelta(days=89)
    rows[2].created_at = clock.now() - timedelta(days=400)  # 안 읽음
    db.flush()
    ids = [r.id for r in rows]
    assert notify.purge_read(db) >= 1
    left = db.scalars(select(Notification.id).where(or_(*(Notification.id == i for i in ids))))
    assert sorted(left) == ids[1:]
