"""환경 설정. 값은 환경 변수 또는 .env에서 읽는다 (접두사 GP_)."""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parents[1]  # src/app


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GP_", env_file=".env", extra="ignore")

    env: Literal["dev", "test", "demo", "prod"] = "dev"
    debug: bool = False

    database_url: str = "postgresql+psycopg://goodpack:goodpack@localhost:5435/goodpack"
    secret_key: SecretStr = SecretStr("dev-only-change-me")

    # 운영(HTTPS)에서는 true. 개발은 http라 false
    cookie_secure: bool = False

    timezone: str = "Asia/Seoul"
    # 파일 저장 위치는 T4 결정 후 확정. 저장 방식이 늘면 Literal에 추가한다.
    file_backend: Literal["local"] = "local"
    file_root: Path = Path("var/files")

    # 개발 서버 바인딩 주소. 다른 기기(사내망·Tailscale)에서 접속하려면 0.0.0.0
    bind_host: str = "127.0.0.1"

    # 알림 링크에 쓰는 내부 ERP 주소 (사내망)
    erp_base_url: str = "http://127.0.0.1:8100"

    # 바로채널 연동 (리스크 D4: 연동 방식 2주차 확인)
    barochannel_url: str | None = None
    barochannel_token: SecretStr | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()
