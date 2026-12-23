"""E2E: 공지 띠 (12/22). 관리 › 공지에서 올리면 위쪽 띠.

닫으면 다른 화면에서도 안 보이고, 고치면 다시 보인다."""

import os
from collections.abc import Iterator

import pytest
from playwright.sync_api import Page, expect
from sqlalchemy import create_engine, delete
from sqlalchemy.orm import Session

from app.core.announce import Announcement
from tests.e2e.conftest import E2E_DB
from tests.e2e.nav import open_menu

pytestmark = pytest.mark.e2e
TITLE = "[E2E 공지] 12/24 18:00 시스템 점검"
SHOTS = os.environ.get("GP_E2E_SHOTS")


@pytest.fixture
def clean(e2e_user: str) -> Iterator[None]:
    engine = create_engine(E2E_DB)

    def run() -> None:
        with Session(engine) as s, s.begin():
            s.execute(delete(Announcement).where(Announcement.title.startswith("[E2E 공지]")))

    run()
    yield
    run()
    engine.dispose()


def test_announce_banner(logged_in: Page, clean: None) -> None:
    page = logged_in
    open_menu(page, "시스템 관리", "공지")
    page.locator(".page-actions").get_by_role("link", name="새 공지").click()
    modal = page.locator("#gp-modal")
    modal.get_by_label("제목").fill(TITLE)
    modal.get_by_label("구분").select_option("warn")
    modal.get_by_label("내용").fill("그동안 ERP·포털을 쓸 수 없어요.\n19:00에 다시 열려요.")
    modal.locator(".modal-foot").get_by_role("button", name="등록").click()
    panel = page.locator("#gp-panel")
    expect(panel.locator(".panel-title")).to_have_text(TITLE)
    expect(page.locator(".toast")).to_have_text("등록했어요")
    panel.locator(".panel-foot").get_by_role("button", name="닫기").click()
    expect(panel).to_be_hidden()

    # 띠는 화면을 다시 그릴 때 보인다 (목록으로 이동)
    open_menu(page, "영업", "견적 관리", "견적")
    band = page.locator(".announce", has_text=TITLE)
    expect(band).to_be_visible()
    band.get_by_text("자세히").click()
    expect(band).to_contain_text("19:00에 다시 열려요")
    if SHOTS:
        page.screenshot(path=f"{SHOTS}/announce.png")
    band.get_by_role("button", name="이 공지 닫기").click()
    expect(band).to_be_hidden()
    open_menu(page, "기준정보", "품목 대장")
    expect(page.locator(".announce", has_text=TITLE)).to_be_hidden()  # 닫은 공지는 계속 안 보인다
    page.reload()
    expect(page.locator(".announce", has_text=TITLE)).to_be_hidden()

    # 고치면 다시 보인다
    open_menu(page, "시스템 관리", "공지")
    page.get_by_role("link", name=TITLE).click()
    panel.get_by_label("제목").fill(TITLE + " (19:30까지로 연장)")
    panel.locator(".panel-foot").get_by_role("button", name="저장").click()
    expect(page.locator(".toast")).to_have_text("저장했어요")
    panel.locator(".panel-foot").get_by_role("button", name="닫기").click()
    expect(page.locator(".announce", has_text="연장")).to_be_visible()

    # 고정하면 닫아도 다음 화면에서 다시 보인다
    page.get_by_role("link", name=TITLE + " (19:30까지로 연장)").click()
    panel.get_by_label("고정").check()
    panel.locator(".panel-foot").get_by_role("button", name="저장").click()
    expect(page.locator(".toast")).to_have_text("저장했어요")
    panel.locator(".panel-foot").get_by_role("button", name="닫기").click()
    band = page.locator(".announce", has_text="연장")
    band.get_by_role("button", name="이 공지 닫기").click()
    expect(band).to_be_hidden()
    open_menu(page, "영업", "견적 관리", "견적")
    expect(page.locator(".announce", has_text="연장")).to_be_visible()
    open_menu(page, "시스템 관리", "공지")

    # 지금 내리기
    page.get_by_role("link", name=TITLE + " (19:30까지로 연장)").click()
    panel.get_by_role("button", name="지금 내리기").click()
    page.locator(".confirm-dialog").get_by_role("button", name="확인").click()
    expect(page.locator(".toast")).to_have_text("공지를 내렸어요")
    panel.locator(".panel-foot").get_by_role("button", name="닫기").click()
    expect(page.locator(".announce", has_text="연장")).to_have_count(0)
