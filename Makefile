# 자주 쓰는 개발 명령. 자세한 내용은 README 참고.
.PHONY: setup db erp portal worker admin migrate revision test e2e lint fmt check demo down

setup:            ## 의존성 설치 + .env + DB 기동 + 마이그레이션
	uv sync
	[ -f .env ] || cp .env.example .env
	uv run playwright install chromium
	$(MAKE) db migrate
	@echo "다음: make admin 으로 로그인 계정을 만드세요"

db:               ## PostgreSQL만 기동 (localhost:5435)
	docker compose up -d --wait postgres

erp:              ## 내부 ERP 개발 서버 http://127.0.0.1:8100
	uv run goodpackerp erp

portal:           ## 협력사 포털 개발 서버 http://127.0.0.1:8200
	uv run goodpackerp portal

worker:           ## 작업 큐 워커
	uv run goodpackerp worker

admin:            ## 개발용 시스템 관리자 계정 만들기 (비밀번호 입력): make admin login=admin
	uv run goodpackerp create-user $(or $(login),admin) 관리자 --role sysadmin

migrate:          ## 마이그레이션 적용 (개발 DB + 테스트 DB)
	uv run alembic upgrade head
	GP_DATABASE_URL=postgresql+psycopg://goodpack:goodpack@localhost:5435/goodpack_test uv run alembic upgrade head

revision:         ## 모델 변경으로 마이그레이션 생성: make revision m="설명"
	uv run alembic revision --autogenerate -m "$(m)"

test:             ## 단위·서비스 테스트
	uv run pytest

e2e:              ## E2E (make erp 실행 중일 때)
	uv run pytest -m e2e --base-url http://127.0.0.1:8100

lint:
	uv run ruff check .
	uv run pyright

fmt:
	uv run ruff format .
	uv run ruff check --fix .

check: lint test  ## CI와 같은 검사
	uv run ruff format --check .

demo:             ## 시연 환경 전체를 컨테이너로 기동
	docker compose --profile app up -d --build

down:
	docker compose --profile app down
