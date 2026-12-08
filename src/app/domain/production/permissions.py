"""Job 권한 코드."""

from app.core.auth.permissions import define

G = "생산"

JOB_VIEW = define("production.job.view", "Job 조회", G)
PREP_EDIT = define("production.prep.edit", "준비 작업 처리 (판배열·목형·판 제작)", G)
DIE_ORDER = define("production.die.order", "목형 발주 (디자인 의뢰 합판 구성 기준)", G)
COST_DECIDE = define(
    "production.cost.decide", "선발주 남는 수량·무산 목형비 처리 결정 (영업 팀장급·재무)", G
)
PLAN_EDIT = define("production.plan.edit", "인쇄 계획 편성·확정", G)
PLATE_EDIT = define("production.plate.edit", "소부 처리 (태블릿)", G)
