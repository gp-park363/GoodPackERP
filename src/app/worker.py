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
    """1분마다 대기 중인 바로채널 알림을 보낸다 (연동했을 때만 쌓인다)."""
    from app.core.db import SessionLocal
    from app.core.notify import deliver_pending

    with SessionLocal.begin() as db:
        return deliver_pending(db)


@app.periodic(cron="0 4 * * *")
@app.task(name="notify.purge_read", queueing_lock="notify.purge_read")
def purge_notifications(timestamp: int) -> int:
    """매일 04:00 읽은 지 오래된 알림을 지운다 (notify.keep_days, 기본 90일)."""
    from app.core.db import SessionLocal
    from app.core.notify import purge_read

    with SessionLocal.begin() as db:
        return purge_read(db)


@app.periodic(cron="0 8 * * *")
@app.task(name="production.design_due", queueing_lock="production.design_due")
def design_due(timestamp: int) -> int:
    """매일 08:00 디자인 컨펌 기한이 지난 Job을 영업·디자인·생산관리에 알린다 (v1.4 3.6)."""
    import app.core.models  # noqa: F401  훅·모델 등록
    from app.core.db import SessionLocal
    from app.domain.production import planning

    with SessionLocal.begin() as db:
        return planning.notify_design_due(db)


@app.periodic(cron="*/5 * * * *")
@app.task(name="sales.release", queueing_lock="sales.release")
def production_release(timestamp: int) -> int:
    """5분마다: 생산 확정 시각(plan.release_times, 기본 11:00·15:00)이 지났고 그 시각 실행이
    없으면 생산 확정을 돌린다 (변경 검토 3.2). 생산 확정한 건수를 돌려준다."""
    import app.core.models  # noqa: F401  훅·모델 등록
    from app.core.db import SessionLocal
    from app.domain.sales import release

    with SessionLocal.begin() as db:
        r = release.run_scheduled(db)
        return r.released if r else 0


@app.periodic(cron="*/5 * * * *")
@app.task(name="progress.handoffs", queueing_lock="progress.handoffs")
def progress_handoffs(timestamp: int) -> int:
    """5분마다: 진행 현황에서 새로 생긴 차례·막힘·기한 지남을 그 부서(영업은 담당)에 알린다."""
    import app.core.models  # noqa: F401  훅·모델 등록
    from app.core.db import SessionLocal
    from app.domain.progress import service as progress

    with SessionLocal.begin() as db:
        return progress.notify_handoffs(db)
