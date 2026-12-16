"""Job 권한 코드."""

from app.core.auth.permissions import define

G = "생산"

JOB_VIEW = define("production.job.view", "Job·작업계획·작업지시 조회 (생산관리 메뉴)", G)
# 메뉴별 조회 (12/16): 생산현장 메뉴
FLOOR_VIEW = define(
    "production.floor.view", "실적 입력·소부 작업·재공 현황·사내 반입 조회 (생산현장 메뉴)", G
)
PREP_EDIT = define("production.prep.edit", "준비 작업 처리 (판배열·목형·판 제작)", G)
DIE_ORDER = define("production.die.order", "목형 발주 (디자인 의뢰 합판 구성 기준)", G)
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
# 판 결정·발주 (변경 검토 2.9): 박·형압판은 디자인, 수지판은 영업·디자인 둘 다 (서로 알림)
FOIL_ORDER = define("production.plate.foil", "박·형압판(PP04) 결정·발주 (디자인)", G)
RESIN_ORDER = define("production.plate.resin", "수지판(PP05) 결정·발주 (영업·디자인)", G)
# 준비 작업별로 처리 권한이 다르면 여기 (없으면 PREP_EDIT)
PREP_PERMS = {"PP04": FOIL_ORDER, "PP05": RESIN_ORDER}
