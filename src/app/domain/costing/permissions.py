"""원가·정산·마감 권한 코드. 역할별 부여는 DB role_permission (마이그레이션에 제안값)."""

from app.core.auth.permissions import define

G = "원가"
VIEW = define("costing.view", "Job 원가·견적 대비 실제·손익 리포트 조회", G)
SETTLE = define("costing.settle", "매입·외주 정산서 작성·확정", G)
CLOSE = define("costing.close", "월 마감 단계 진행·잠금·잠금 해제", G)
