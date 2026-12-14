"""출하·재고 권한 코드. 역할별 부여는 DB role_permission (마이그레이션에 제안값)."""

from app.core.auth.permissions import define

G = "출하"
VIEW = define("shipping.view", "출하·재고 조회", G)
EDIT = define("shipping.edit", "출하 지시·적재·출하 확정 (매출 확정)", G)
STOCK_MOVE = define(
    "shipping.stock.move", "재고 이동: Lot 위치 옮기기 (공정 완료 재고 → 완제품 창고 등)", G
)
