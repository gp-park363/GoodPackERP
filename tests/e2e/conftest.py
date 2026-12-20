"""E2E: 실행 중인 서버가 쓰는 DB(기본: 개발 DB)에 E2E 사용자를 준비한다."""

import os

import pytest
from playwright.sync_api import Page
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401  모든 테이블 등록 (app_user → partner FK 해석)
from app.core.auth.models import AppUser
from app.core.auth.service import create_user

E2E_DB = os.environ.get(
    "GP_E2E_DATABASE_URL", "postgresql+psycopg://goodpack:goodpack@localhost:5435/goodpack"
)
E2E_LOGIN, E2E_PASSWORD = "e2e-admin", "e2e-password-1"


@pytest.fixture(scope="session")
def e2e_user() -> str:
    engine = create_engine(E2E_DB)
    with Session(engine) as s, s.begin():
        if not s.scalar(select(AppUser.id).where(AppUser.login == E2E_LOGIN)):
            create_user(s, E2E_LOGIN, "E2E 관리자", E2E_PASSWORD, roles=("sysadmin",))
    engine.dispose()
    return E2E_LOGIN


@pytest.fixture
def logged_in(page: Page, base_url: str, e2e_user: str) -> Page:
    page.goto(base_url + "/login")
    page.get_by_label("아이디").fill(e2e_user)
    page.get_by_label("비밀번호").fill(E2E_PASSWORD)
    page.get_by_role("button", name="로그인").click()
    page.wait_for_url(base_url + "/progress")  # ERP 첫 화면 (12/18)
    return page
