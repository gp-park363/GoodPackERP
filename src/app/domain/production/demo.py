"""M3 데모 데이터: 수주 1차 확정 → 생산 확정 → Job·MRP·발주서 → 발주 (공급사 회신 대기).

M2 데모(sales.demo) 다음에 넣는다. 데모 수주에 Job이 있으면 아무것도 하지 않는다.
데모 고객(00105)의 수주·발주만 다룬다 (직접 넣은 수주는 건드리지 않는다, 12/16).
포털에서 회신을 시험하려면 한국제지(V0004) 소속 사용자를 만든다:
    uv run goodpackerp create-user <로그인> <이름> --partner V0004 \
        --role partner_work
"""

from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.masterdata import demo as md_demo
from app.domain.masterdata.models import Layout, MaterialPrice, Partner
from app.domain.material import service as material
from app.domain.material.models import PurchaseOrder, PurchaseOrderLine
from app.domain.production import service as prod
from app.domain.production.models import Job
from app.domain.sales import release
from app.domain.sales import service as sales
from app.domain.sales.demo import DEMO_PO
from app.domain.sales.models import Design, SalesOrder


def seed_production_demo(db: Session) -> list[str]:
    order = db.scalar(select(SalesOrder).where(SalesOrder.customer_po == DEMO_PO))
    insert = db.scalar(select(Design).where(Design.code == "I001050005100-D01-00"))
    if order is None or insert is None or order.status == "cancelled":
        return []
    if db.scalar(select(Job.id).where(Job.order_id == order.id).limit(1)):
        return []
    log: list[str] = []
    log += _ensure_sheet_prices(db)
    # 데모 제품은 기존 제품: 인쇄 사양·칼사이즈 확정 (생산 확정 조건, 12/18)
    md_demo.confirm_specs(db, [ln.item for ln in order.lines])
    if order.status == "draft":
        if insert.status == "sent":
            sales.reply_proof(db, insert, "confirmed", replied_by="김담당")
            log.append(f"디자인 {insert.code} 컨펌")
        sales.confirm_order(db, order)  # 1차 확정 (디자인·목형이 확정돼 있어 납기까지)
        log.append(f"수주 {order.code} 1차 확정")
    db.flush()  # 명령줄 세션은 autoflush가 꺼져 있어 확정 상태가 아래 조회에 보이게
    # 생산 확정 (스케줄잡과 같은 절차): 데모 고객의 확정 수주만
    for o in db.scalars(
        select(SalesOrder).where(
            SalesOrder.status == "confirmed", SalesOrder.customer_id == order.customer_id
        )
    ).unique():
        if prod.order_jobs(db, o.id):
            continue
        r = release.run(db, order=o)
        if not r.released:
            why = next((e["reasons"] for e in r.results if e["reasons"]), [])
            log.append(f"수주 {o.code}: 생산 확정하지 못했어요 ({'; '.join(why[:1])})")
            continue
        log.append(f"수주 {o.code} 생산 확정 → Job {len(prod.order_jobs(db, o.id))}개")
    jobs = list(db.scalars(select(Job).where(Job.order_id == order.id)).unique())
    for job in jobs:
        log.append(f"Job {job.code}: 투입 {job.input_sheets}매, 준비 작업 {len(job.prep_tasks)}건")
    for po in db.scalars(
        select(PurchaseOrder)
        .join(PurchaseOrderLine, PurchaseOrderLine.po_id == PurchaseOrder.id)
        .where(
            PurchaseOrder.status == "draft",
            PurchaseOrderLine.job_id.in_([j.id for j in jobs]),
        )
    ).unique():
        material.send_po(db, po)
        log.append(f"발주 {po.code} → {po.partner.name} (회신 대기)")
    db.flush()
    return log


def _ensure_sheet_prices(db: Session) -> list[str]:
    """합판 구성 L00105001201의 시트 자재(원지·원단)에 공급사 단가가 있어야
    MRP가 발주서를 만든다."""
    lay = db.scalar(select(Layout).where(Layout.code == "L00105001201"))
    supplier = db.scalar(select(Partner).where(Partner.code == "V0004"))
    if lay is None or supplier is None:
        return []
    log = []
    for item_id, price in ((lay.sheet_item_id, 180), (lay.liner_item_id, 260)):
        if item_id and not db.scalar(
            select(MaterialPrice.id).where(MaterialPrice.item_id == item_id)
        ):
            db.add(
                MaterialPrice(
                    item_id=item_id,
                    partner_id=supplier.id,
                    price_unit="SHT",
                    unit_price=Decimal(price),
                )
            )
            log.append(f"자재 단가 추가: {supplier.name} {price}원/매")
    db.flush()
    return log
