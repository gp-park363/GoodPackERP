"""MES·외주 권한 코드. 역할별 부여는 DB role_permission (마이그레이션에 제안값)."""

from app.core.auth.permissions import define

G = "생산"
RESULT_EDIT = define("mes.result.edit", "공정 실적·Split 입력 (태블릿)", G)
MOVE_RECEIVE = define("mes.move.receive", "사내 반입 수령 확인·수량 차이 처리", G)

OUT = "외주"
OS_VIEW = define("outsource.view", "외주 발주 조회", OUT)
OS_EDIT = define("outsource.edit", "사급 출고·외주처 대리 입력·외주 변경 요청 (생산관리)", OUT)
# 외주 발주 보내기·단가 (12/24 발주는 영업): 생산 확정 때 초안, 외주처 단가가 있으면 저절로 발송
OS_ORDER = define("outsource.order", "외주 발주 단가·금액·발송 (영업)", OUT)

P = "포털"
PORTAL_OS_VIEW = define("portal.os.view", "포털: 외주 발주 조회", P)
PORTAL_OS_REPLY = define("portal.os.reply", "포털: 외주 회신·작업 일정", P)
PORTAL_OS_RESULT = define("portal.os.result", "포털: 수령 확인·작업 실적", P)
PORTAL_OS_SHIP = define("portal.os.ship", "포털: 출고 (직송·사내 반입·고객 직납·인수 증빙)", P)

# 파렛트 (12/23): 종류 등록·입고·출고(용도)·조정. 포장 사용은 포장 정보에서 저절로 (실적 권한)
PALLET_EDIT = define("production.pallet.edit", "파렛트 종류 등록·입출고·재고 조정", G)
