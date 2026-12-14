"""구매·입고 권한 코드 (내부 ERP). 역할별 부여는 DB role_permission."""

from app.core.auth.permissions import define

G = "구매"

VIEW = define("purchase.view", "발주·입고 조회", G)
ORDER_EDIT = define("purchase.order.edit", "발주서 작성·발주·대리 입력·조정 승인", G)
RECEIVE = define("purchase.receive", "입고 처리", G)
PREORDER = define("purchase.preorder", "원지·원단 선발주 (가수주, 합판 미확정 가능, 영업)", G)
SHEET_ORDER = define("purchase.sheet.order", "원지·원단 발주 관리 (영업)", G)

P = "포털"
PORTAL_PO_VIEW = define("portal.po.view", "포털: 발주 조회", P)
PORTAL_PO_REPLY = define("portal.po.reply", "포털: 발주 회신·납품 일정 확약", P)
PORTAL_PO_SHIP = define("portal.po.ship", "포털: 출하 통지", P)
