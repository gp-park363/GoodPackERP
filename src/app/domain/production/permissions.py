"""Job 권한 코드."""

from app.core.auth.permissions import define

G = "생산"

JOB_VIEW = define("production.job.view", "Job 조회", G)
PREP_EDIT = define("production.prep.edit", "준비 작업 처리 (판배열·목형·판 제작)", G)
PLAN_EDIT = define("production.plan.edit", "인쇄 계획 편성·확정", G)
PLATE_EDIT = define("production.plate.edit", "소부 처리 (태블릿)", G)
