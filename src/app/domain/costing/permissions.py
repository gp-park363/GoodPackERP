"""원가·정산·마감 권한 코드. 역할별 부여는 DB role_permission (마이그레이션에 제안값)."""

from app.core.auth.permissions import define

G = "원가"
# 재무 메뉴 조회 나누기 (12/16): 원가 조회 = 손익, 매입 정산·매출 마감은 따로
VIEW = define("costing.view", "Job 원가·견적 대비 실제·손익 리포트 조회", G)
SETTLE_VIEW = define("costing.settle.view", "매입·외주 정산 조회", G)
CLOSE_VIEW = define("costing.close.view", "월 마감(매출 확정·마감) 조회", G)
SETTLE = define("costing.settle", "매입·외주 정산서 작성·확정 (전체)", G)
# 정산은 발주한 쪽이 (12/18 역할 체계):
# 원지·원단·구매품 = 영업, 부자재·부속품 = 관리, 외주 = 영업 (12/18 2차)
SETTLE_SHEET = define("costing.settle.sheet", "원지·원단·구매품 매입 정산서 작성·확정 (영업)", G)
SETTLE_SUB = define("costing.settle.sub", "부자재·부속품 매입 정산서 작성·확정 (관리)", G)
SETTLE_OUTSOURCE = define("costing.settle.outsource", "외주 정산서 작성·확정 (영업)", G)
SETTLE_KIND = {"sheet": SETTLE_SHEET, "sub": SETTLE_SUB, "outsource": SETTLE_OUTSOURCE}
CLOSE = define("costing.close", "월 마감 단계 진행·잠금·잠금 해제", G)

# 협력사 포털 (12/18): 회신·실적·출고 역할과 정산 역할로 나눈다
PORTAL_SETTLEMENT = define(
    "portal.settlement", "포털: 정산서 조회 (확정된 매입·외주 정산)", "포털"
)
