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
