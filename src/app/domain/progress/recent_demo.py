"""데모: 12/25~26 바뀐 흐름을 보여 주는 데이터 (전체 데모 흐름 뒤에 넣는다).

- 고객 발주에서 고친 비고: 생산 확정한 데모 식품 고객 발주(F2)의
  판·제품 비고를 이 고객 발주에서만 고친다
- 게시판: 부서 사이 공유·문의 글 (고객 발주·품목·판에 붙인 글)
- 생산 뒤 리비전: 생산에 쓰인 데모 화장품 박스를 고객 요청으로 리비전 (리비전 이력 탭)

기준정보 쪽(기준 파렛트·구성품 포장 방식·판·제품 비고)은
masterdata 데모에서 고객 발주보다 먼저 넣는다.
"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.board import service as board
from app.domain.board.models import BoardPost
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item, Layout
from app.domain.progress.demo import MARK
from app.domain.sales import notes as order_notes
from app.domain.sales.models import SalesOrder

BOX = "F001050002300"  # 데모 화장품 칼라합지박스 (생산·출하까지 간 제품)
FIRST_TITLE = "[데모] 소스 단상자 이번 고객 발주 코팅 변경"  # 이 글이 있으면 이미 넣은 것


def _order(db: Session, po: str) -> SalesOrder | None:
    return db.scalar(select(SalesOrder).where(SalesOrder.customer_po == f"{MARK}-{po}"))


def seed_recent_demo(db: Session) -> list[str]:
    if db.scalar(select(BoardPost.id).where(BoardPost.title == FIRST_TITLE)):
        return []
    log: list[str] = []
    sauce_order, gift_order = _order(db, "F2"), _order(db, "F3")
    box = db.scalar(select(Item).where(Item.code == BOX))

    # ---- 고객 발주 비고: 생산 확정한 고객 발주에서 이번 고객 발주만 고친다 (기준정보는 그대로)
    if sauce_order is not None:
        order_notes.ensure(db, sauce_order)
        line = next(ln for ln in sauce_order.lines if ln.status != "cancelled")
        if line.layout_id:
            order_notes.save(
                db,
                sauce_order,
                "plate",
                line.layout_id,
                "이번 고객 발주는 납기 임박: 코팅 뒤 바로 톰슨",
                [("OP02", "고객 요청으로 UV 코팅 한 단계 낮게 (이번 고객 발주만)")],
            )
        order_notes.save(
            db,
            sauce_order,
            "line",
            line.id,
            "6,000개 중 1,000개를 먼저 출하할 수 있게 포장",
            [],
        )
        log.append(
            f"[12/26] {sauce_order.code} 고객 발주 비고 고침 (판: 코팅 변경, 제품: 먼저 출하)"
        )

    # ---- 게시판: 부서 사이 공유·문의
    posts = []
    if sauce_order is not None:
        posts.append(
            board.create_post(
                db,
                category="share",
                title=FIRST_TITLE,
                body="고객 요청으로 이번 고객 발주만 UV 코팅을 한 단계 낮춰요. 고객 발주 비고 탭에 "
                "적어 두었고 작업지시에도 보여요. 기준정보(다음 고객 발주)는 그대로예요.",
                entity="sales_order",
                entity_id=sauce_order.id,
                depts=("planning", "floor"),
                quiet=True,
            )
        )
    if gift_order is not None:
        gift = next(ln.item for ln in gift_order.lines if ln.demand_kind == "order")
        posts.append(
            board.create_post(
                db,
                category="question",
                title="[데모] 선물세트 형압 깊이 기준 문의",
                body="시안 견본과 같은 깊이로 가려면 형압판을 새로 만들어야 하나요?",
                entity="item",
                entity_id=gift.id,
                depts=("design", "die"),
                quiet=True,
            )
        )
    lay = db.scalar(select(Layout).where(Layout.code == "L00105001201"))
    if lay is not None:
        posts.append(
            board.create_post(
                db,
                category="etc",
                title="[데모] 칼라합지박스 목형 보관 위치 옮김",
                body="목형창고 A01 → A02로 옮겼어요. 관리번호는 목형 대장에서 바꿨어요.",
                entity="layout",
                entity_id=lay.id,
                depts=("die", "planning"),
                quiet=True,
            )
        )
    if posts:
        log.append(f"[12/26] 게시판 글 {len(posts)}건 (공유·문의·기타)")

    # ---- 생산 뒤 리비전: 생산에 쓰인 박스는 비고·포장 정보만, 사양은 리비전으로
    if box is not None and md.in_production(db, box.id):
        new = md.revise_item(db, box, "고객 요청: 높이 120 → 125, 바코드 위치 변경")
        md.update_item(db, new, {"height": (box.height or 120) + 5}, allow_duplicate=True)
        md.save_notes(
            db,
            new,
            "바코드 위치 변경: 뒷면 아래 (리비전 1부터)",
            [(n.process_code, n.text) for n in md.process_notes(db, new)],
        )
        log.append(f"[12/26] {box.code} → 리비전 {new.code} (높이 125, 바코드 위치)")
    return log
