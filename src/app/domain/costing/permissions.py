"""원가·정산·마감 권한 코드. 역할별 부여는 DB role_permission (마이그레이션에 제안값)."""

from app.core.auth.permissions import define

G = "원가"
# 재무 메뉴 조회 나누기 (12/16): 원가 조회 = 손익, 매입 정산·매출 마감은 따로
VIEW = define("costing.view", "Job 원가·견적 대비 실제·손익 리포트 조회", G)
SETTLE_VIEW = define("costing.settle.view", "매입·외주 정산 조회", G)
CLOSE_VIEW = define("costing.close.view", "월 마감(매출 확정·마감) 조회", G)
SETTLE = define("costing.settle", "매입·외주 정산서 작성·확정", G)
CLOSE = define("costing.close", "월 마감 단계 진행·잠금·잠금 해제", G)
