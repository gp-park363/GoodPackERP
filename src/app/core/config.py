"""환경 설정. 값은 환경 변수 또는 .env에서 읽는다 (접두사 GP_)."""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parents[1]  # src/app
DEV_SECRET_KEY = "dev-only-change-me"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GP_", env_file=".env", extra="ignore")

    # staging: 운영 서버 옆의 테스트 서버 (입력·기능 연습, 새 버전 먼저 확인).
    # 데이터·로그인은 운영과 따로
    env: Literal["dev", "test", "demo", "staging", "prod"] = "dev"
    debug: bool = False

    database_url: str = "postgresql+psycopg://goodpack:goodpack@localhost:5435/goodpack"
    secret_key: SecretStr = SecretStr(DEV_SECRET_KEY)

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

    # 로그인 화면의 "운영 서버로 / 테스트 서버로" 링크 (같은 앱의 다른 서버 주소). 비우면 링크 없음
    other_server_url: str | None = None

    # 바로채널 연동 (리스크 D4: 연동 방식 2주차 확인)
    barochannel_url: str | None = None
    barochannel_token: SecretStr | None = None
    # 바로채널 바로가기 (링크 로그인, 12/22 plan/old/sso_integration_guide.md).
    # 주소는 바로채널 화면 주소(https://…), 키는 바로채널 BARO_ERP_SSO_SECRET과 같은 값.
    # 둘 다 있어야 메뉴에 보인다. 본인 계정으로 들어가기만 하므로 테스트 서버에서도 쓸 수 있다
    barochannel_web_url: str | None = None
    barochannel_sso_secret: SecretStr | None = None

    @property
    def barochannel_sso_on(self) -> bool:
        return bool(self.barochannel_web_url and self.barochannel_sso_secret)

    @model_validator(mode="after")
    def _check_prod(self) -> Settings:
        """운영(prod)에서 개발용 값으로 뜨지 않게 막는다."""
        if self.env == "staging" and self.barochannel_url:
            # 테스트 서버는 운영 데이터 복사본을 쓸 수 있다
            # → 실제 협력사·직원에게 알림이 나가면 안 된다
            raise ValueError("테스트 서버(staging)에서는 GP_BAROCHANNEL_URL을 비워 두세요.")
        if self.env != "prod":
            return self
        problems = []
        key = self.secret_key.get_secret_value()
        if key == DEV_SECRET_KEY or len(key) < 32:
            problems.append("GP_SECRET_KEY: 32자 이상 임의 값 (openssl rand -hex 32)")
        if not self.cookie_secure:
            problems.append("GP_COOKIE_SECURE=true (HTTPS 전용 쿠키)")
        if self.debug:
            problems.append("GP_DEBUG=false")
        if problems:
            raise ValueError("운영 설정을 확인해 주세요: " + "; ".join(problems))
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
