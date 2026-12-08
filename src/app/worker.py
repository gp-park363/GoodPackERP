"""procrastinate 작업 큐 (바로채널 알림, 엑셀 일괄 등록, 월 마감 집계)."""

from procrastinate import App, PsycopgConnector

from app.core.config import get_settings


def _conninfo() -> str:
    # procrastinate는 psycopg 순수 URL을 쓴다 (SQLAlchemy 드라이버 표기 제거)
    return get_settings().database_url.replace("postgresql+psycopg://", "postgresql://")


app = App(connector=PsycopgConnector(conninfo=_conninfo()))


@app.task(name="ping")
def ping() -> str:
    return "pong"


@app.periodic(cron="* * * * *")
@app.task(name="notify.deliver_pending", queueing_lock="notify.deliver_pending")
def deliver_notifications(timestamp: int) -> int:
    """1분마다 대기 중인 바로채널 알림을 보낸다."""
    from app.core.db import SessionLocal
    from app.core.notify import deliver_pending

    with SessionLocal.begin() as db:
        return deliver_pending(db)


@app.periodic(cron="0 8 * * *")
@app.task(name="production.design_due", queueing_lock="production.design_due")
def design_due(timestamp: int) -> int:
    """매일 08:00 디자인 컨펌 기한이 지난 Job을 영업·디자인·생산관리에 알린다 (v1.4 3.6)."""
    import app.core.models  # noqa: F401  훅·모델 등록
    from app.core.db import SessionLocal
    from app.domain.production import planning

    with SessionLocal.begin() as db:
        return planning.notify_design_due(db)
