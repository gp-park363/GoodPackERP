# 좋은상자 ERP 앱 이미지 (erp-web, portal-web, worker 공용)
FROM python:3.15-slim

# WeasyPrint(PDF 출력) 의존 라이브러리 + 한글 폰트
RUN apt-get update && apt-get install -y --no-install-recommends \
      libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.13.8 /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
WORKDIR /app

COPY pyproject.toml uv.lock .python-version README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
COPY migrations ./migrations
COPY alembic.ini ./
RUN uv sync --frozen --no-dev

# root가 아닌 계정으로 실행한다. 업로드 파일 볼륨(/app/var/files)은 이 계정이 쓴다.
RUN useradd --create-home --uid 1000 app && mkdir -p var/files && chown -R app:app var
USER app

EXPOSE 8000
CMD ["uvicorn", "app.web.erp.main:app", "--host", "0.0.0.0", "--port", "8000"]
