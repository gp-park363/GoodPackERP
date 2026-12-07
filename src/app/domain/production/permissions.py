"""Job 권한 코드."""

from app.core.auth.permissions import define

G = "생산"

JOB_VIEW = define("production.job.view", "Job 조회", G)
PREP_EDIT = define("production.prep.edit", "준비 작업 처리 (판배열·목형·판 제작)", G)
