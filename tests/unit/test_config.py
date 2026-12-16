"""운영(prod) 설정 검사: 개발용 값으로는 뜨지 않는다."""

import pytest
from pydantic import ValidationError

from app.core.config import Settings

GOOD = {"env": "prod", "secret_key": "x" * 64, "cookie_secure": True, "debug": False}


def _settings(**kw: object) -> Settings:
    return Settings(_env_file=None, **{**GOOD, **kw})  # type: ignore[arg-type]


def test_prod_ok() -> None:
    assert _settings().env == "prod"


@pytest.mark.parametrize(
    ("kw", "msg"),
    [
        ({"secret_key": "dev-only-change-me"}, "GP_SECRET_KEY"),
        ({"secret_key": "short"}, "GP_SECRET_KEY"),
        ({"cookie_secure": False}, "GP_COOKIE_SECURE"),
        ({"debug": True}, "GP_DEBUG"),
    ],
)
def test_prod_rejects_dev_values(kw: dict[str, object], msg: str) -> None:
    with pytest.raises(ValidationError, match=msg):
        _settings(**kw)


def test_dev_allows_defaults() -> None:
    Settings(_env_file=None, env="dev")  # type: ignore[call-arg]


def test_staging_rejects_barochannel() -> None:
    """테스트 서버는 운영 데이터 복사본을 쓸 수 있어 실제 알림이 나가면 안 된다."""
    with pytest.raises(ValidationError, match="GP_BAROCHANNEL_URL"):
        Settings(_env_file=None, env="staging", barochannel_url="https://x")  # type: ignore[call-arg]
    Settings(_env_file=None, env="staging")  # type: ignore[call-arg]


def test_staging_session_cookie_is_separate(monkeypatch: pytest.MonkeyPatch) -> None:
    """운영과 같은 IP(포트만 다름)에서 쿠키가 섞이지 않게 테스트 서버는 이름이 다르다."""
    from app.web.shared import auth

    assert auth.cookie_name("erp") == "gp_erp_session"
    staging = Settings(_env_file=None, env="staging")  # type: ignore[call-arg]
    monkeypatch.setattr(auth, "get_settings", lambda: staging)
    assert auth.cookie_name("erp") == "gp_erp_session_staging"
    assert auth.cookie_name("portal") == "gp_portal_session_staging"
