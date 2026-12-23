"""운영 설정 변경 화면과 샘플 통합 현황 숨김 (12/21)."""

import re
from collections.abc import Callable, Iterator
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from app.core import setting
from app.core.auth.models import AppUser
from app.core.db import get_db
from app.core.errors import BusinessError
from app.web.erp import setting_form as sf
from app.web.erp.main import app
from tests.service.test_auth import csrf_of, login

pytestmark = pytest.mark.db


@pytest.fixture
def client(make_user: Callable[..., AppUser], db: Session) -> Iterator[TestClient]:
    c = TestClient(app)
    login(c, make_user(roles=("sysadmin",)))
    c.headers["X-CSRF-Token"] = csrf_of(c.get("/progress").text)

    def override() -> Iterator[Session]:
        sp = db.begin_nested()  # 요청마다 savepoint: 오류면 그 요청만 되돌린다
        try:
            yield db
            if sp.is_active:
                sp.commit()
        except Exception:
            if sp.is_active:
                sp.rollback()
            raise

    app.dependency_overrides[get_db] = override
    yield c
    app.dependency_overrides.pop(get_db)


def post(c: TestClient, d: setting.SettingDef[Any], **data: Any) -> Any:
    url = f"/admin/settings/{d.key}"
    token = re.search(r'name="token" value="(\w+)"', c.get(url).text)
    assert token
    return c.post(url, data={"token": token[1], **data}, follow_redirects=False)


def form_of(d: setting.SettingDef[Any], value: Any) -> FormData:
    """화면이 지금 값을 그대로 보냈을 때의 폼."""
    k = sf.kind(d)
    if k == "map":
        return FormData([(f"value.{c}", str(n)) for c, n in value.items()])
    if k == "multi":
        return FormData([("value", c) for c in sf.split(value)])
    if k == "bool":
        return FormData([("value", "on" if value else "off")])
    return FormData([("value", str(value))])


def test_every_setting_has_a_form() -> None:
    """새 설정을 더하면 묶음·문구를 빠뜨리지 않게, 기본값은 그대로 저장된다."""
    prefixes = {p for _, ps in sf.GROUPS for p in ps}
    assert set(sf.HINTS) <= set(setting.REGISTRY)
    for key, d in setting.REGISTRY.items():
        if key.startswith("test."):
            continue
        assert key.split(".")[0] in prefixes, key
        for v in sf.literal_values(d):
            if isinstance(v, str):
                assert v in sf.hint(d).choices, f"{key}: {v}"
        parsed = sf.parse(d, form_of(d, d.default))
        if sf.kind(d) == "multi" or sf.hint(d).check:
            assert sorted(sf.split(parsed)) == sorted(sf.split(d.default)), key
        else:
            assert parsed == d.default, key


def test_every_setting_page_opens(client: TestClient) -> None:
    page = client.get("/admin/settings").text
    assert "원단 지종(지종배합) 코드" in page and "골유형 코드" in page  # 번호 형식 뜻 (12/23)
    for key in setting.REGISTRY:
        if key.startswith("test."):
            continue
        assert f'href="/admin/settings/{key}"' in page, key
        assert client.get(f"/admin/settings/{key}").status_code == 200, key
    assert client.get("/admin/settings/no.such").status_code == 404


def test_change_reset_and_history(client: TestClient, db: Session) -> None:
    d = setting.QUOTE_VALID_DAYS
    r = post(client, d, action="save", value="45", note="영업 설명회 결정")
    assert r.status_code == 303 and setting.get(db, d) == 45
    page = client.get(f"/admin/settings/{d.key}").text
    assert "30 → 45" in page and "영업 설명회 결정" in page and "테스트 사용자" in page
    r = post(client, d, action="reset", value="45", note="다시 논의")
    assert r.status_code == 303 and setting.get(db, d) == 30
    assert "45 → 30" in client.get(f"/admin/settings/{d.key}").text
    assert [h.action for h in setting.history(db, d)] == ["reset", "update"]


def test_change_needs_reason_and_fresh_page(client: TestClient, db: Session) -> None:
    d = setting.QUOTE_VALID_DAYS
    assert post(client, d, action="save", value="45", note=" ").status_code == 422
    assert post(client, d, action="save", value="30", note="그대로").status_code == 422
    assert post(client, d, action="reset", note="이미 기본").status_code == 422
    r = client.post(f"/admin/settings/{d.key}", data={"token": "old", "value": "45", "note": "x"})
    assert r.status_code == 409
    assert setting.get(db, d) == 30 and not setting.history(db, d)


def test_multi_and_company_through_page(client: TestClient, db: Session) -> None:
    d = setting.REQUEST_REQUIRED_I
    r = post(client, d, action="save", value=["print_method", "name"], note="결정")
    assert r.status_code == 303 and setting.get(db, d) == "name, print_method"
    r = post(client, setting.COMPANY_CEO, action="save", value="홍길동", note="입력")
    assert r.status_code == 303 and setting.company(db)["ceo"] == "홍길동"


@pytest.mark.parametrize(
    ("d", "value"),
    [
        (setting.SHIFT_DAY_START, "25:00"),
        (setting.RELEASE_TIMES, "11:00, 세시"),
        (setting.RELEASE_TIMES, ""),
        (setting.QUOTE_TIERS, "1000, 많이"),
        (setting.QUOTE_VALID_DAYS, "0"),
        (setting.QUOTE_VALID_DAYS, "1.5"),
        (setting.QUOTE_VALID_DAYS, "NaN"),
        (setting.QUOTE_MARGIN_RATE, "20"),
        (setting.PLATE_TYPE_DEFAULT, "XX"),
        (setting.ERP_LOGIN_MAX_FAILURES, "0"),
        (setting.REGISTRY["auth.erp_idle_minutes"], "0"),
    ],
)
def test_bad_values_are_rejected(d: setting.SettingDef[Any], value: str) -> None:
    with pytest.raises(BusinessError):
        sf.parse(d, FormData([("value", value)]))


def test_values_are_normalised() -> None:
    def parse(d: setting.SettingDef[Any], v: str) -> Any:
        return sf.parse(d, FormData([("value", v)]))

    assert parse(setting.RELEASE_TIMES, "15:00, 9:30, 15:00") == "09:30,15:00"
    assert parse(setting.QUOTE_TIERS, "3,000 / 1,000") == "1000, 3000"
    assert parse(setting.PREP_BUFFER_DAYS, "0.5") == Decimal("0.5")
    assert parse(setting.YIELD_DECIMALS, "") is None


def test_only_admin_settings_can_open(make_user: Callable[..., AppUser]) -> None:
    c = TestClient(app)
    login(c, make_user(roles=("sales",)))
    c.headers["X-CSRF-Token"] = csrf_of(c.get("/progress").text)
    key = setting.QUOTE_VALID_DAYS.key
    assert c.get(f"/admin/settings/{key}").status_code == 403
    assert c.post(f"/admin/settings/{key}", data={"value": "45"}).status_code == 403
    assert c.get("/demo/dashboard").status_code == 403


def test_sample_dashboard_is_not_in_menu(client: TestClient) -> None:
    r = client.get("/", headers={"referer": "http://testserver/status"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/progress"
    page = client.get("/progress").text
    assert "통합 현황" not in page and "482.6" not in page
