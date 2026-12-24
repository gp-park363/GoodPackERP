"""구매·입고 권한 코드 (내부 ERP). 역할별 부여는 DB role_permission."""

from app.core.auth.permissions import define

G = "구매"

VIEW = define("purchase.view", "발주·입고 조회 (전체)", G)
ORDER_EDIT = define("purchase.order.edit", "발주서 작성·발주·조정 승인 (전체, 대리 입력 포함)", G)
# 전화·메일로 받은 공급사 회신·일정 변경만 대신 넣는다 (12/16, 생산관리). 작성·조정 승인은 안 됨
REPLY_PROXY = define("purchase.reply.proxy", "공급사 회신·일정 변경 대리 입력 (전화·메일)", G)
RECEIVE = define("purchase.receive", "입고 처리 (전체)", G)
PREORDER = define("purchase.preorder", "원지·원단 선발주 (가수주, 판 구성 미확정 가능, 영업)", G)
# 원지·원단 / 부자재·부속품 구분 권한 (12/16). 위의 전체 권한은 두 구분 모두
SHEET_VIEW = define("purchase.sheet.view", "원지·원단 발주·입고 조회", G)
SHEET_ORDER = define(
    "purchase.sheet.order", "원지·원단 발주 작성·발주·조정 승인 (영업 원지·원단 발주 포함)", G
)
SHEET_RECEIVE = define("purchase.sheet.receive", "원지·원단 입고 처리", G)
SUB_VIEW = define("purchase.sub.view", "부자재 발주·입고·재고 조회", G)
SUB_ORDER = define("purchase.sub.order", "부자재 발주 작성·발주 (관리)", G)
SUB_RECEIVE = define("purchase.sub.receive", "부자재 입고 처리 (일정 없이 입고 포함, 관리)", G)
# 조정 승인 (12/18 역할 체계): 부자재는 관리리더. 원지·원단·부속품은 발주하는 영업이 그대로
SUB_ADJUST = define("purchase.sub.adjust", "부자재 발주 조정 승인 (관리리더)", G)
# 구매 부속품 (12/24): 영업이 발주·조정·정산, 생산관리가 입고
ACC_VIEW = define("purchase.acc.view", "구매 부속품 발주·입고·재고 조회", G)
ACC_ORDER = define("purchase.acc.order", "구매 부속품 발주 작성·발주·조정 승인 (영업)", G)
ACC_RECEIVE = define(
    "purchase.acc.receive", "구매 부속품 입고 처리 (일정 없이 입고 포함, 생산관리)", G
)
ADJUST_PERMS = {"sheet": SHEET_ORDER, "acc": ACC_ORDER, "sub": SUB_ADJUST}
# 구분 → (조회, 발주, 입고)
GROUP_PERMS = {
    "sheet": (SHEET_VIEW, SHEET_ORDER, SHEET_RECEIVE),
    "acc": (ACC_VIEW, ACC_ORDER, ACC_RECEIVE),
    "sub": (SUB_VIEW, SUB_ORDER, SUB_RECEIVE),
}

P = "포털"
PORTAL_PO_VIEW = define("portal.po.view", "포털: 발주 조회", P)
PORTAL_PO_REPLY = define("portal.po.reply", "포털: 발주 회신·납품 일정 확약", P)
PORTAL_PO_SHIP = define("portal.po.ship", "포털: 출하 통지", P)
