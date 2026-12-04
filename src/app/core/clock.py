"""시간 기준. DB에는 TIMESTAMPTZ(UTC)로 저장하고, 업무 날짜·화면 표시는 설정 시간대(Asia/Seoul)."""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from app.core.config import get_settings


def local_tz() -> ZoneInfo:
    return ZoneInfo(get_settings().timezone)


def now() -> datetime:
    return datetime.now(UTC)


def today() -> date:
    """업무 날짜 (채번의 날짜 부분, 납기 계산 기준)."""
    return datetime.now(local_tz()).date()


def to_local(dt: datetime) -> datetime:
    return dt.astimezone(local_tz())
