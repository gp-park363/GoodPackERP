"""Job 권한 코드."""

from app.core.auth.permissions import define

G = "생산"

JOB_VIEW = define("production.job.view", "Job·작업계획·작업지시 조회 (생산관리 메뉴)", G)
# 메뉴별 조회 (12/16): 생산현장 메뉴
FLOOR_VIEW = define(
    "production.floor.view", "실적 입력·소부 작업·재공 현황·사내 반입 조회 (생산현장 메뉴)", G
)
PREP_EDIT = define("production.prep.edit", "준비 작업 처리 (목형·판 제작)", G)
DIE_ORDER = define(
    "production.die.order", "목형 발주·입고 (목형실: 의뢰 합판 구성·생산 확정 Job)", G
)
COST_DECIDE = define(
    "production.cost.decide", "선발주 남는 수량·무산 목형비 처리 결정 (영업 팀장급·재무)", G
)
PLAN_EDIT = define("production.plan.edit", "작업계획 작성·확정 (오늘 야간·내일 주간)", G)
# 공정 팀장 (12/16): 확정된 작업계획에 기계·순서. 사용자 담당 공정만 (관리 → 사용자)
EQUIPMENT_ASSIGN = define(
    "production.equipment.assign", "작업계획 기계 배정·순서 (공정 팀장, 담당 공정만)", G
)
PLATE_EDIT = define("production.plate.edit", "소부 처리 (디자인부 출력실)", G)
# 소부 처리와 나눔 (12/16): 인쇄 중 판 불량을 찾은 현장이 재소부를 요청한다 (소부 처리 권한으로도)
PLATE_REMAKE = define("production.plate.remake", "재소부 요청 (인쇄 중 판 불량, 현장)", G)
# 박·형압판·수지판 발주 (12/17): 영업 업무. 디자인부 인원은 추가 역할(design_plate)로 받는다
FOIL_ORDER = define("production.plate.foil", "박·형압판(PP04) 발주·입고 (영업·추가 역할)", G)
RESIN_ORDER = define("production.plate.resin", "수지판(PP05) 발주·입고 (영업·추가 역할)", G)
# 생산 확정 뒤 변경 승인 (12/18): 영업의 수량 변경·라인 취소·공정 변경 요청.
# 추가 역할 production_change (생산관리 중 권한자)
CHANGE_APPROVE = define(
    "production.change.approve", "생산 확정 뒤 변경 승인 (수량·라인 취소·공정, 추가 역할)", G
)
# 준비 작업별로 처리 권한이 다르면 여기 (없으면 PREP_EDIT)
# 준비 작업을 처리하는 부서 (12/17): 목형 = 목형실, 박·형압판·수지판 = 영업
PREP_PERMS = {"PP03": DIE_ORDER, "PP04": FOIL_ORDER, "PP05": RESIN_ORDER}
