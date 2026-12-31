"""견적·디자인·발주서 권한 코드. 역할별 부여는 DB role_permission (마이그레이션에 제안값)."""

from app.core.auth.permissions import define

G = "영업"

VIEW = define("sales.view", "견적·발주서 조회 (영업 메뉴)", G)
# 메뉴별 조회 (12/16): 디자인 메뉴. 견적·발주서 상세는 링크로 볼 수 있다 (목록은 영업 조회)
DESIGN_VIEW = define(
    "design.view", "디자인 의뢰·작업·검토, 디자인부 화면 조회 (디자인 메뉴)", "디자인"
)
QUOTE_EDIT = define("sales.quote.edit", "견적 작성·제출 (자기가 쓴 견적)", G)
# 영업리더 (12/31): 다른 사람이 쓴 견적도. 저장·칼선 의뢰·파일·제출·확정·실주·다시 작성·전환 모두
QUOTE_LEAD = define("sales.quote.lead", "다른 사람이 쓴 견적도 처리 (영업리더)", G)
DESIGN_EDIT = define("sales.design.edit", "디자인 작업·시안 발송", G)
DESIGN_CONFIRM = define("sales.design.confirm", "디자인 컨펌 기록·확정", G)
# 디자인리더 (12/28): 담당자가 정해진 디자인 작업도 처리 (사양·파일·디자인비·컨펌·확정·진행 현황)
DESIGN_LEAD = define("sales.design.lead", "다른 담당자의 디자인 작업도 처리 (디자인리더)", G)
DESIGN_OUTPUT = define(
    "sales.design.output", "교정지 번호·별색·CIP 데이터 (디자인부 출력실, 변경 검토 2.4)", G
)
ORDER_EDIT = define("sales.order.edit", "발주서 등록·수정", G)
# 생산 확정 수동 실행 (12/18): 영업 = 자기가 작성한 발주서, 영업리더·생산리더 =
# 전부(ORDER_RELEASE)
RELEASE_OWN = define("sales.order.release.own", "자기 발주서 생산 확정 수동 실행 (영업 담당자)", G)
ORDER_CONFIRM = define("sales.order.confirm", "발주서 1차 확정·납기 최종 확정·취소", G)
ORDER_RELEASE = define(
    "sales.order.release", "생산 확정 수동 실행 전체 (영업리더·생산리더, 생산 확정 조건 검사)", G
)
DESIGN_REVIEW = define(
    "sales.design.review", "디자인 검토 회신: 가능·조건부 가능·불가 (디자인부, 변경 검토 3.5)", G
)
REQUEST_EDIT = define("sales.request.edit", "디자인·칼선 의뢰 작성·제출 (영업)", G)
REQUEST_ACCEPT = define(
    "sales.request.accept", "디자인 의뢰 접수·작업·확정·보완 요청 (디자인부)", G
)
DIE_REQUEST_ACCEPT = define("sales.request.die", "칼선 의뢰 접수·작업·칼선 확정 (목형실)", G)
INVOICE_EDIT = define(
    "sales.invoice.edit", "거래명세표 무상 수량·개발비 등 항목 (출하 확정 전, 변경 검토 3.8)", G
)
ORDER_PURCHASE = define(
    "sales.order.purchase",
    "구매 완제품 발주 (페트 박스 등, 입고 → 출하, 변경 검토 3.2)",
    G,
)
PORTAL_DESIGN = define(
    "portal.design",
    "포털: 고객 디자인팀 데이터 등록·시안 컨펌 (변경 검토 3.7)",
    "포털",
)
