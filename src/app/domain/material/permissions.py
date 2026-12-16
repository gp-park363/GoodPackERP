"""구매·입고 권한 코드 (내부 ERP). 역할별 부여는 DB role_permission."""

from app.core.auth.permissions import define

G = "구매"

VIEW = define("purchase.view", "발주·입고 조회", G)
ORDER_EDIT = define("purchase.order.edit", "발주서 작성·발주·조정 승인 (대리 입력 포함)", G)
# 전화·메일로 받은 공급사 회신·일정 변경만 대신 넣는다 (12/16, 생산관리). 작성·조정 승인은 안 됨
REPLY_PROXY = define("purchase.reply.proxy", "공급사 회신·일정 변경 대리 입력 (전화·메일)", G)
RECEIVE = define("purchase.receive", "입고 처리", G)
PREORDER = define("purchase.preorder", "원지·원단 선발주 (가수주, 합판 미확정 가능, 영업)", G)
SHEET_ORDER = define("purchase.sheet.order", "원지·원단 발주 관리 (영업)", G)

P = "포털"
PORTAL_PO_VIEW = define("portal.po.view", "포털: 발주 조회", P)
PORTAL_PO_REPLY = define("portal.po.reply", "포털: 발주 회신·납품 일정 확약", P)
PORTAL_PO_SHIP = define("portal.po.ship", "포털: 출하 통지", P)
