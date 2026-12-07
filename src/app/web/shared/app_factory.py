"""두 FastAPI 앱(내부 ERP, 협력사 포털)의 공통 생성 코드."""

from fastapi import FastAPI, Request
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.orm.exc import StaleDataError

import app.core.models  # noqa: F401  모든 테이블·M3 훅 등록 (포털은 라우터만으로는 다 안 읽힌다)
from app.core.auth.service import AppName
from app.core.config import BASE_DIR, get_settings
from app.core.db import engine
from app.core.errors import BusinessError, ConflictError
from app.web.shared.auth import AuthMiddleware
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

    return app
