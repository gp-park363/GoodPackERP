"""새 알림 (12/21): 보고 있는 화면에 숫자·토스트로 뜨고, 누르면 그 건으로 간다."""

import os
from collections.abc import Iterator

import pytest
from playwright.sync_api import Page, expect
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import Session

from app.core import notify
from app.core.auth.models import AppUser
from tests.e2e.conftest import E2E_DB

pytestmark = pytest.mark.e2e
KIND = "e2e.notice"
SHOTS = os.environ.get("GP_E2E_SHOTS")


@pytest.fixture
def db(e2e_user: str) -> Iterator[Session]:
    engine = create_engine(E2E_DB)
    with Session(engine) as s:
        yield s
        s.rollback()
        s.execute(delete(notify.Notification).where(notify.Notification.kind == KIND))
        s.commit()
    engine.dispose()


def test_new_notice_toast_and_open(
    logged_in: Page, base_url: str, db: Session, e2e_user: str
) -> None:
    page = logged_in
    bell = page.get_by_role("link", name="알림, 안 읽음")
    expect(bell).to_be_visible()
    page.wait_for_function("Object.keys(localStorage).some((k) => k.startsWith('gp-notice-'))")
    before = int((bell.get_attribute("aria-label") or "").split()[-1].removesuffix("건"))

    uid = db.scalar(select(AppUser.id).where(AppUser.login == e2e_user))
    assert uid is not None
    title = "납기 최종 확정 필요 SO-E2E"
    notify.notify(db, KIND, title, body="디자인 확정", link="/sales/orders", user_ids=[uid])
    db.commit()
    page.evaluate("checkNotices()")  # 1분을 기다리지 않는다
    toast = page.locator("a.toast")
    expect(toast).to_have_text(title)
    expect(bell).to_have_attribute("aria-label", f"알림, 안 읽음 {before + 1}건")
    if SHOTS:
        page.wait_for_timeout(300)
        page.screenshot(path=f"{SHOTS}/toast.png")
    page.evaluate("checkNotices()")
    expect(toast).to_have_count(1)  # 같은 알림은 한 번만

    if SHOTS:
        page.goto(base_url + "/notifications?show=all")
        page.screenshot(path=f"{SHOTS}/list.png")
        page.set_viewport_size({"width": 390, "height": 844})
        page.screenshot(path=f"{SHOTS}/phone.png")
        page.set_viewport_size({"width": 1280, "height": 720})
    page.goto(base_url + "/notifications")
    page.get_by_role("link", name=title).click()
    page.wait_for_url(base_url + "/sales/orders")
    expect(bell).to_have_attribute("aria-label", f"알림, 안 읽음 {before}건")
