"""진행 현황 데모 (12/18): 데모 식품·데모 전자에도 견적·고객 발주를 단계별로 3건씩.

진행 현황 화면에서 칸 모양(진행 중·막힘·완료·해당 없음)과 차례 부서가 고루 보이게 한다.
- 데모 식품: ① 견적 제출 + 디자인 의뢰 접수 대기 ② 무지 소스 생산 중(자재·생산 차례, 납기 임박)
  ③ 선물세트 고객 발주 등록(1차 확정 전) ④ 과자 A·B + 소스 3품목
  고객 발주 등록 (목록 「외 n」 마우스 오버)
- 데모 전자: ① 외박스 고객 발주 확정, 대 시안 컨펌 대기(영업 차례) ② 부품 박스 생산 끝 → 부분 출하
  ③ 싸바리 케이스 견적 작성
seed_catalog_demo(고객·제품·판 구성) 뒤에 넣는다. 이미 넣었으면 빈 목록.
"""

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock
from app.domain.costing.demo import finish_job
from app.domain.masterdata.models import Customer, Item, Layout
from app.domain.production.models import Job
from app.domain.sales import prep, release
from app.domain.sales import request as req_svc
from app.domain.sales import service as sales
from app.domain.sales.models import Design, SalesOrder
from app.domain.shipping import service as shipping

D = Decimal
MARK = "DEMO-PG"  # 데모 표시(customer_po) 앞머리 (이미 넣었는지 확인)


def _item(db: Session, cust: Customer, name: str) -> Item:
    it = db.scalar(select(Item).where(Item.customer_id == cust.id, Item.name == name))
    assert it is not None, name
    return it


def _layout(db: Session, cust: Customer, name: str) -> Layout:
    lay = db.scalar(
        select(Layout).where(
            Layout.customer_id == cust.id, Layout.name == name, Layout.status == "confirmed"
        )
    )
    assert lay is not None, name
    return lay


def _design(db: Session, item: Item, *, confirm: bool) -> Design:
    """디자인 작업 → 시안 발송 (→ 고객 컨펌)."""
    d = sales.create_design(db, {"item_id": item.id, "due_date": clock.today() + timedelta(7)})
    sales.send_proof(db, d)
    if confirm:
        sales.reply_proof(db, d, "confirmed", replied_by="고객 담당")
    return d


def _order(
    db: Session,
    cust: Customer,
    po: str,
    days: int,
    lines: list[tuple[Item, Layout, int, int]],
) -> SalesOrder:
    o = sales.create_order(
        db,
        {
            "customer_id": cust.id,
            "due_date": clock.today() + timedelta(days),
            "customer_po": f"{MARK}-{po}",
        },
    )
    for it, lay, qty, price in lines:
        sales.add_order_line(
            db,
            o,
            {"item_id": it.id, "qty": D(qty), "unit_price": D(price), "layout_id": lay.id},
        )
    for ln in o.lines:
        ln.due_date = o.due_date
    return o


def seed_progress_demo(db: Session) -> list[str]:
    if db.scalar(select(SalesOrder.id).where(SalesOrder.customer_po.like(f"{MARK}-%")).limit(1)):
        return []
    food = db.scalar(select(Customer).where(Customer.name == "데모 식품"))
    elec = db.scalar(select(Customer).where(Customer.name == "데모 전자"))
    if food is None or elec is None:
        return []  # seed_catalog_demo가 먼저
    log: list[str] = []
    today = clock.today()

    # ---- 데모 식품 ① 견적 제출 + 디자인 의뢰 (디자인실 접수 대기)
    snack_a, snack_b = (
        _item(db, food, "과자 단상자 A (초코)"),
        _item(db, food, "과자 단상자 B (딸기)"),
    )
    lay_snack = _layout(db, food, "과자 단상자 A·B 혼합")
    q = sales.create_quote(db, {"customer_id": food.id, "note": "데모: 과자 단상자 리뉴얼"})
    qa = sales.add_quote_line(db, q, snack_a.id, lay_snack.id, tiers="10,000 / 20,000")
    qb = sales.add_quote_line(db, q, snack_b.id, lay_snack.id, tiers="10,000 / 20,000")
    sales.transition_quote(db, q, "send")
    r = req_svc.create_from_quote(db, q, [qa.id, qb.id], {"due_date": today + timedelta(30)})
    log.append(f"[진행 현황] 데모 식품 견적 {q.code} 제출 + 디자인 의뢰 {r.code} 접수 대기")

    # ---- 데모 식품 ② 무지 소스: 생산 확정 → Job (자재 입고·생산 차례), 납기 4일 뒤
    sauce = _item(db, food, "무지 소스 단상자")
    _design(db, sauce, confirm=True)  # 무지라도 UV 코팅 후공정 → 디자인 필요 (12/18)
    o = _order(db, food, "F2", 4, [(sauce, _layout(db, food, "무지 소스 단상자 2조"), 6000, 210)])
    release.confirm_and_release(db, o)
    log.append(f"[진행 현황] 데모 식품 고객 발주 {o.code} 생산 확정 (자재·생산 진행, 납기 임박)")

    # ---- 데모 식품 ③ 선물세트: 고객 발주 등록만 (1차 확정 전, 영업 차례)
    gift = _item(db, food, "명절 선물세트 박스 (패드 2장)")
    _design(db, gift, confirm=True)
    _design(db, _item(db, food, "선물세트 패드"), confirm=True)  # 구성품도 인쇄 품목
    o = _order(db, food, "F3", 25, [(gift, _layout(db, food, "선물세트 박스 + 패드"), 3000, 1850)])
    log.append(f"[진행 현황] 데모 식품 고객 발주 {o.code} 등록 (1차 확정 전)")

    # ---- 데모 식품 ④ 3품목 고객 발주: 목록은 앞 2개만, 「외 1」에 마우스를 올리면 전체 제품·수량
    o = _order(
        db,
        food,
        "F4",
        30,
        [
            (snack_a, lay_snack, 10000, 95),
            (snack_b, lay_snack, 10000, 95),
            (sauce, _layout(db, food, "무지 소스 단상자 2조"), 4000, 210),
        ],
    )
    log.append(f"[진행 현황] 데모 식품 고객 발주 {o.code} 3품목 등록 (1차 확정 전)")

    # ---- 데모 전자 ① 외박스 소·대: 1차 확정, 대는 시안 컨펌 대기 (영업 차례)
    outer_s, outer_l = _item(db, elec, "외박스 소"), _item(db, elec, "외박스 대")
    lay_outer = _layout(db, elec, "외박스 소·대 혼합")
    _design(db, outer_s, confirm=True)
    _design(db, outer_l, confirm=False)
    o = _order(
        db, elec, "E1", 14, [(outer_s, lay_outer, 4000, 680), (outer_l, lay_outer, 4000, 720)]
    )
    sales.confirm_order(db, o)
    log.append(f"[진행 현황] 데모 전자 고객 발주 {o.code} 1차 확정, 외박스 대 시안 컨펌 대기")

    # ---- 데모 전자 ② 부품 박스: 생산 끝 → 일부만 출하 (출하 차례)
    parts = _item(db, elec, "부품 박스")
    _design(db, parts, confirm=True)
    o = _order(db, elec, "E2", 6, [(parts, _layout(db, elec, "부품 박스 2조"), 2000, 1250)])
    release.confirm_and_release(db, o)
    for job in db.scalars(select(Job).where(Job.order_id == o.id)):
        finish_job(db, job)
    line = o.lines[0]
    stock = sum((f for _, f in shipping.free_lots(db, line.item_id)), D(0))
    qty = min(D(800), stock)
    if qty > 0:
        sh = shipping.create_shipment(db, o, {line.id: qty}, vehicle="1톤 트럭")
        shipping.load(db, sh)
        shipping.confirm(db, sh, None)
        log.append(f"[진행 현황] 데모 전자 고객 발주 {o.code} 생산 완료, {qty:,.0f}개 먼저 출하")
    else:
        log.append(f"[진행 현황] 데모 전자 고객 발주 {o.code} 생산 완료 (출하 대기)")

    # ---- 데모 전자 ③ 싸바리 케이스: 견적 작성 중 (영업 차례)
    case = _item(db, elec, "이어폰 싸바리 케이스")
    q = sales.create_quote(db, {"customer_id": elec.id, "note": "데모: 이어폰 케이스 신규"})
    ql = sales.add_quote_line(
        db, q, case.id, _layout(db, elec, "싸바리 케이스 2조").id, tiers="3,000 / 5,000"
    )
    # 준비비 항목은 골라 더한다 (12/26): 기준 단가로 채운 항목 + 샘플비
    rows = [*prep.fees(ql).items(), ("sample", Decimal(50000))]
    sales.set_quote_prep(db, q, ql, None, "separate", rows)
    log.append(f"[진행 현황] 데모 전자 견적 {q.code} 작성 중 (준비비에 샘플비)")
    db.flush()
    return log
