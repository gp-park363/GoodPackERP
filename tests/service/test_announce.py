"""공지 띠 (12/22): 게시 기간·보일 곳, 관리 화면(등록·수정·지금 내리기), ERP·포털 띠."""

from collections.abc import Callable, Iterator
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core import announce, clock
from app.core.announce import Announcement
from app.core.auth.models import AppUser
from app.core.db import SessionLocal
from app.web.erp.main import app as erp_app
from app.web.portal.main import app as portal_app
from tests.service.test_me import signed_in

pytestmark = pytest.mark.db
MARK = "[테스트 공지]"


def _local(dt) -> str:
    return clock.to_local(dt).strftime("%Y-%m-%dT%H:%M")


@pytest.fixture
def cleanup() -> Iterator[None]:
    """화면은 자기 DB 세션으로 읽으므로 커밋한 공지를 쓰고 끝나면 지운다."""
    yield
    with SessionLocal.begin() as s:
        s.execute(delete(Announcement).where(Announcement.title.startswith(MARK)))


def test_current_by_period_and_app(db: Session) -> None:
    now = clock.now()
    h = timedelta(hours=1)

    def add(title: str, app: str, start, end=None, tone: str = "info") -> None:
        db.add(Announcement(app=app, tone=tone, title=MARK + title, starts_at=start, ends_at=end))

    add("지금 ERP", "erp", now - h)
    add("지금 둘 다 주의", "both", now - h, now + h, tone="warn")
    add("지금 포털", "portal", now - h)
    add("예정", "erp", now + h)
    add("끝남", "erp", now - 2 * h, now - h)
    db.flush()

    def titles(app: str) -> list[str]:
        return [a.title.removeprefix(MARK) for a in announce.current(db, app) if MARK in a.title]

    assert titles("erp") == ["지금 둘 다 주의", "지금 ERP"]  # 주의 먼저
    assert titles("portal") == ["지금 둘 다 주의", "지금 포털"]
    states = {
        a.title.removeprefix(MARK): announce.state(a) for a in db.scalars(select(Announcement))
    }
    assert states["예정"] == "예정" and states["끝남"] == "끝남" and states["지금 ERP"] == "게시 중"


def test_save_checks_fields(db: Session) -> None:
    with pytest.raises(announce.AnnounceErrors) as e:
        announce.save(db, {"title": "", "app": "x"})
    assert set(e.value.errors) == {"title", "app"}
    now = clock.now()
    with pytest.raises(announce.AnnounceErrors) as e:
        announce.save(
            db,
            {
                "title": MARK,
                "app": "erp",
                "starts_at": _local(now + timedelta(hours=2)),
                "ends_at": _local(now + timedelta(hours=1)),
            },
        )
    assert "ends_at" in e.value.errors
    a = announce.save(db, {"title": MARK + " 바로", "app": "erp"})  # 시작을 비우면 지금부터
    assert announce.state(a) == "게시 중" and a.ends_at is None


def test_end_now_also_for_scheduled(db: Session) -> None:
    later = clock.now() + timedelta(days=1)
    a = announce.save(db, {"title": MARK + " 예정", "app": "erp", "starts_at": _local(later)})
    assert announce.state(a) == "예정"
    announce.end_now(db, a)
    assert announce.state(a) == "끝남"
    with pytest.raises(announce.BusinessError, match="이미 끝난"):
        announce.end_now(db, a)


def test_admin_screens_and_banners(make_user: Callable[..., AppUser], cleanup: None) -> None:
    admin = signed_in(erp_app, make_user(roles=("sysadmin",)))
    assert "공지" in admin.get("/admin/announcements").text
    r = admin.post(
        "/admin/announcements/new",
        data={"title": MARK + " 점검", "app": "both", "tone": "warn", "body": "18시부터\n한 시간"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    url = r.headers["location"].split("?")[0]
    assert "게시 중" in admin.get(url).text

    # 로그인한 ERP·포털 화면 위쪽에 띠, 내용은 [자세히]
    other = signed_in(erp_app, make_user(roles=("sales",)))
    page = other.get("/progress").text
    assert MARK + " 점검" in page and "announce-warn" in page and "18시부터" in page
    assert "data-pinned" not in page.split(MARK + " 점검")[0].rsplit("data-announce=", 1)[-1]
    partner = signed_in(portal_app, make_user(roles=("partner_work",), partner=True))
    assert MARK + " 점검" in partner.get("/").text

    # 보일 곳을 ERP만으로 고치면 포털에서 빠진다
    r = admin.post(url, data={"title": MARK + " 점검", "app": "erp", "tone": "warn"})
    assert r.status_code == 200
    assert MARK not in partner.get("/").text
    assert MARK + " 점검" in other.get("/progress").text

    # 지금 내리기 → 모든 화면에서 사라진다
    r = admin.post(url + "/end", follow_redirects=False)
    assert r.status_code == 303
    assert MARK not in other.get("/progress").text
    assert "끝남" in admin.get(url).text


def test_admin_needs_settings_permission(make_user: Callable[..., AppUser]) -> None:
    sales = signed_in(erp_app, make_user(roles=("sales",)))
    assert sales.get("/admin/announcements").status_code == 403
    r = sales.post("/admin/announcements/new", data={"title": MARK, "app": "erp"})
    assert r.status_code == 403


def test_login_screen_and_pinned(cleanup: None) -> None:
    """로그인 화면에는 '로그인 화면에도' 공지만, 고른 앱의 로그인 화면에만. 고정은 맨 위."""
    now = clock.now() - timedelta(minutes=1)
    with SessionLocal.begin() as s:
        for title, app, login, pinned in (
            (" 로그인 둘 다", "both", True, False),
            (" 로그인 포털", "portal", True, False),
            (" 업무만", "both", False, False),
            (" 고정", "erp", False, True),
        ):
            s.add(
                Announcement(
                    app=app, title=MARK + title, starts_at=now, show_on_login=login, pinned=pinned
                )
            )
    erp_login = TestClient(erp_app).get("/login").text
    assert MARK + " 로그인 둘 다" in erp_login
    assert MARK + " 로그인 포털" not in erp_login and MARK + " 업무만" not in erp_login
    portal_login = TestClient(portal_app).get("/login").text
    assert MARK + " 로그인 둘 다" in portal_login and MARK + " 로그인 포털" in portal_login

    with SessionLocal() as s:
        mine = [a for a in announce.current(s, "erp") if a.title.startswith(MARK)]
    assert mine[0].title == MARK + " 고정" and mine[0].pinned  # 고정이 맨 위
    assert {a.title for a in mine} == {MARK + t for t in (" 고정", " 로그인 둘 다", " 업무만")}


def test_save_flags(db: Session) -> None:
    a = announce.save(
        db, {"title": MARK + " 깃발", "app": "erp", "show_on_login": "on", "pinned": "on"}
    )
    assert a.show_on_login and a.pinned
    announce.save(db, {"title": MARK + " 깃발", "app": "erp"}, a)  # 체크를 풀면 꺼진다
    assert not a.show_on_login and not a.pinned
