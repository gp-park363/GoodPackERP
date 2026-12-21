"""M2 데모 데이터: 견적 → 디자인 컨펌 → 수주 (통합 시나리오 9: 미컨펌 디자인이면 확정 불가).

기준정보 데모(masterdata.demo)가 먼저 있어야 한다. 데모 고객(00105)의 견적이 있으면 아무것도
하지 않는다 (직접 넣은 견적·수주가 있어도 더한다, 12/16).
`uv run goodpackerp seed-demo` 가 기준정보에 이어 이 데이터도 넣는다.
"""

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Customer, Item, Layout, RoutingLine
from app.domain.sales import service as svc
from app.domain.sales.models import Design, Quote

PRE_SPLIT = 8  # 박스 라우팅 OP00~OP06 줄 수 (masterdata.demo)
DEMO_PO = "PO-DEMO-0001"  # 데모 수주 (생산·출하 데모는 이 고객의 수주만 다룬다)
DEMO_CUSTOMER = "00105"


def _align_insert_routing(db: Session, box: Item, insert: Item) -> bool:
    """예전 데모(속지 표준 라우팅 INSERT)로 만든 DB면
    속지의 Split 전 공정을 박스와 맞춘다 (7.3 ④)."""
    box_lines = md.routing_lines(db, box.id)[:PRE_SPLIT]
    ins_lines = md.routing_lines(db, insert.id)
    if [ln.process_code for ln in ins_lines] == [ln.process_code for ln in box_lines]:
        return False
    for ln in ins_lines:
        db.delete(ln)
    db.flush()
    for ln in box_lines:
        db.add(
            RoutingLine(
                item_id=insert.id,
                seq=ln.seq,
                process_code=ln.process_code,
                process_detail_id=ln.process_detail_id,
                is_outsourced=ln.is_outsourced,
                partner_id=ln.partner_id,
            )
        )
    db.flush()
    md.refresh_completeness(db, insert)
    return True


def seed_product_demo(db: Session) -> list[str]:
    """제품 기준정보 쪽: 속지 라우팅 맞춤, 품목 확정, 판 구성 확정, 디자인 버전.
    견적·수주 없이 기준정보만 넣을 때도 쓴다 (seed-demo --master). 디자인이 있으면 건너뛴다."""
    box = db.scalar(select(Item).where(Item.code == "F001050002300"))
    insert = db.scalar(select(Item).where(Item.code == "I001050005100"))
    lay = db.scalar(select(Layout).where(Layout.code == "L00105001201"))
    if not (box and insert and lay):
        return []
    if db.scalar(select(Design.id).where(Design.item_id == box.id).limit(1)):
        return []
    log: list[str] = []
    today = clock.today()

    if _align_insert_routing(db, box, insert):
        log.append("속지 공정을 박스 Split 전 공정과 맞춤")
    # 수주 이력이 있는 품목으로 두고 판 구성을 확정한다
    for it in (box, insert):
        if it.status == "draft" and not it.is_incomplete:
            md.confirm_item_on_order(db, it)
            log.append(f"품목 확정 {it.code}")
    if lay.status == "draft":
        md.confirm_layout(db, lay)
        log.append(f"판 구성 확정 {lay.code}")

    # ---- 디자인: 박스는 2차 시안에서 컨펌, 속지는 시안 발송 후 회신 대기
    due = today + timedelta(days=21)
    d_box = svc.create_design(
        db, {"item_id": box.id, "due_date": due, "design_fee": Decimal(300000)}
    )
    svc.transition_design(db, d_box, "start")
    svc.send_proof(db, d_box, sent_on=today - timedelta(days=6))
    svc.reply_proof(
        db,
        d_box,
        "revision",
        changes="로고 크기 10% 키움, 뒷면 문구 수정",
        replied_on=today - timedelta(days=5),
    )
    svc.send_proof(db, d_box, sent_on=today - timedelta(days=3))
    svc.reply_proof(
        db, d_box, "confirmed", replied_by="김담당", replied_on=today - timedelta(days=2)
    )
    d_ins = svc.create_design(db, {"item_id": insert.id, "due_date": due})
    svc.send_proof(db, d_ins, sent_on=today - timedelta(days=1))
    log.append(f"디자인 {d_box.code} 컨펌 완료, {d_ins.code} 시안 발송(회신 대기)")
    db.flush()
    return log


def seed_sales_demo(db: Session) -> list[str]:
    cust = db.scalar(select(Customer).where(Customer.code == "00105"))
    if cust is None or db.scalar(select(Quote.id).where(Quote.customer_id == cust.id).limit(1)):
        return []
    box = db.scalar(select(Item).where(Item.code == "F001050002300"))
    lay = db.scalar(select(Layout).where(Layout.code == "L00105001201"))
    if not (box and lay):
        return []
    log = seed_product_demo(db)
    due = clock.today() + timedelta(days=21)

    # ---- 견적: 세트 박스 (박스 + 속지 같은 판), 수량 구간 4개
    q = svc.create_quote(db, {"customer_id": cust.id, "note": "데모: 칼라합지 세트 박스"})
    line = svc.add_quote_line(db, q, box.id, lay.id, tiers="1,000 / 1,900 / 3,000 / 5,000")
    line.prep_cost = Decimal(300000)  # 디자인비 (별도 청구)
    svc.recalc_line(db, q, line)
    svc.transition_quote(db, q, "send")
    tier = next(t for t in line.tiers if t.qty == 1900)
    log.append(f"견적 {q.code}: 1,900개 단가 {tier.unit_price:,.0f}원")

    # ---- 수주: 견적 1,900개 구간 전환 → 속지 3,800 자동 추가. 속지 미컨펌 → 생산 확정 대기
    order = svc.quote_to_order(db, q, {line.id: tier.id})
    order.due_date = due
    order.customer_po = DEMO_PO
    for ln in order.lines:
        ln.due_date = due
    log.append(
        f"수주 {order.code}: 박스 1,900 + 속지 3,800 "
        "(속지 디자인 컨펌 대기: 1차 확정은 되고 생산 확정은 컨펌 뒤)"
    )
    db.flush()
    return log
