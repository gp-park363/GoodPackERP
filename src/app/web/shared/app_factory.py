"""두 FastAPI 앱(내부 ERP, 협력사 포털)의 공통 생성 코드."""

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.orm.exc import StaleDataError
from starlette.concurrency import run_in_threadpool

import app.core.models  # noqa: F401  모든 테이블·M3 훅 등록 (포털은 라우터만으로는 다 안 읽힌다)
from app.core import system
from app.core.auth.service import AppName
from app.core.config import BASE_DIR, get_settings
from app.core.db import SessionLocal, engine
from app.core.errors import BusinessError, ConflictError
from app.web.shared.auth import AuthMiddleware
from app.web.shared.error_pages import ErrorLogMiddleware
from app.web.shared.responses import error_response


def create_base_app(title: str, app_name: AppName) -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title=title,
        debug=settings.debug,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(AuthMiddleware, app_name=app_name)
    # 인증 바깥: 인증·화면 어디서 난 오류든 기록하고 오류 번호를 보여 준다 (12/23)
    app.add_middleware(ErrorLogMiddleware, source=app_name)
    app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

    @app.exception_handler(BusinessError)
    def _business_error(request: Request, exc: BusinessError) -> Response:
        return error_response(request, exc)

    @app.exception_handler(StaleDataError)
    def _stale(request: Request, _exc: StaleDataError) -> Response:
        return error_response(request, ConflictError())

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict[str, str]:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return {"status": "ok", "db": "ok"}

    @app.get("/healthz/jobs", include_in_schema=False)
    async def healthz_jobs() -> Response:
        """서버 밖 감시용 (12/23): 자동 작업·생산 확정·백업·디스크에 주의가 있으면 503.
        /healthz(웹·DB)는 컨테이너 상태 검사에 쓰므로 자동 작업 상태를 넣지 않는다.
        항목 이름만 돌려준다 (로그인 없이 열리므로)."""

        def run() -> list[str]:
            system.maybe_watch()
            with SessionLocal() as db:
                return [i.key for i in system.check(db).items if i.warn and i.alert]

        warns = await run_in_threadpool(run)
        return JSONResponse(
            {"status": "warn" if warns else "ok", "warn": warns}, status_code=503 if warns else 200
        )

    return app
