"""procrastinate 작업 큐: 정해진 시각에 도는 자동 작업.

12/23 묶음 3: 실행 시각(cron)은 core/system.py TASKS 한 곳에 두고 시스템 현황이 같은 값으로 늦음을
판단한다. 작업 안에서 난 오류는 오류 기록(error_log)에 남기고 다시 던진다 (작업 큐에는 실패로 남음).
"""

import functools
from collections.abc import Callable
from typing import Any

from procrastinate import App, PsycopgConnector

from app.core import errorlog
from app.core.config import get_settings
from app.core.system import TASKS


def _conninfo() -> str:
    # procrastinate는 psycopg 순수 URL을 쓴다 (SQLAlchemy 드라이버 표기 제거)
    return get_settings().database_url.replace("postgresql+psycopg://", "postgresql://")


app = App(connector=PsycopgConnector(conninfo=_conninfo()))


def logged[F: Callable[..., Any]](name: str) -> Callable[[F], F]:
    """작업 안의 오류를 오류 기록에 남기고 다시 던진다."""

    def deco(fn: F) -> F:
        @functools.wraps(fn)
        def run(*args: Any, **kwargs: Any) -> Any:
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                errorlog.record(exc, source="worker", task=name)
                raise

        return run  # type: ignore[return-value]

    return deco


def periodic(name: str) -> Callable[[Callable[..., Any]], Any]:
    """TASKS[name]의 cron으로 등록한다 (오류 기록 포함)."""

    def deco(fn: Callable[..., Any]) -> Any:
        task = app.task(name=name, queueing_lock=name)(logged(name)(fn))
        return app.periodic(cron=TASKS[name].cron)(task)

    return deco


@app.task(name="ping")
def ping() -> str:
    return "pong"


@periodic("notify.deliver_pending")
def deliver_notifications(timestamp: int) -> int:
    """1분마다 대기 중인 바로채널 알림을 보낸다 (연동했을 때만 쌓인다)."""
    from app.core.db import SessionLocal
    from app.core.notify import deliver_pending

    with SessionLocal.begin() as db:
        return deliver_pending(db)


@periodic("notify.purge_read")
def purge_notifications(timestamp: int) -> int:
    """매일 04:00 읽은 지 오래된 알림을 지운다 (notify.keep_days, 기본 90일)."""
    from app.core.db import SessionLocal
    from app.core.notify import purge_read

    with SessionLocal.begin() as db:
        return purge_read(db)


@periodic("production.design_due")
def design_due(timestamp: int) -> int:
    """매일 08:00 디자인 컨펌 기한이 지난 Job을 영업·디자인·생산관리에 알린다 (v1.4 3.6)."""
    import app.core.models  # noqa: F401  훅·모델 등록
    from app.core.db import SessionLocal
    from app.domain.production import planning

    with SessionLocal.begin() as db:
        return planning.notify_design_due(db)


@periodic("sales.release")
def production_release(timestamp: int) -> int:
    """5분마다: 생산 확정 시각(plan.release_times, 기본 11:00·15:00)이 지났고 그 시각 실행이
    없으면 생산 확정을 돌린다 (변경 검토 3.2). 생산 확정한 건수를 돌려준다."""
    import app.core.models  # noqa: F401  훅·모델 등록
    from app.core.db import SessionLocal
    from app.domain.sales import release

    with SessionLocal.begin() as db:
        r = release.run_scheduled(db)
        return r.released if r else 0


@periodic("progress.handoffs")
def progress_handoffs(timestamp: int) -> int:
    """5분마다: 진행 현황에서 새로 생긴 차례·막힘·기한 지남을 그 부서(영업은 담당)에 알린다."""
    import app.core.models  # noqa: F401  훅·모델 등록
    from app.core.db import SessionLocal
    from app.domain.progress import service as progress

    with SessionLocal.begin() as db:
        return progress.notify_handoffs(db)


@periodic("system.watch")
def system_watch(timestamp: int) -> int:
    """5분마다: 시스템 현황을 점검해 주의로 바뀐 항목을 시스템 관리자에게 알린다 (12/23)."""
    import app.core.models  # noqa: F401  훅·모델 등록
    from app.core import system
    from app.core.db import SessionLocal

    with SessionLocal.begin() as db:
        return system.watch(db)


@periodic("system.cleanup")
def system_cleanup(timestamp: int) -> dict[str, int]:
    """매일 04:30: 끝난 작업 큐 기록·오래된 오류·끝난 세션을 지운다 (12/23). 감사 기록은 그대로."""
    import app.core.models  # noqa: F401
    from app.core import system
    from app.core.db import SessionLocal

    with SessionLocal.begin() as db:
        return system.cleanup(db)


@periodic("sales.quote_plates")
def quote_plates(timestamp: int) -> int:
    """매일 04:40: 유효 기한이 지나고 정한 날수가 지난 견적의 견적 판을 중지한다 (12/25 판 대장)."""
    import app.core.models  # noqa: F401  훅·모델 등록
    from app.core.db import SessionLocal
    from app.domain.sales import service as sales

    with SessionLocal.begin() as db:
        return sales.stop_expired_quote_plates(db)
