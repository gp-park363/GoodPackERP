"""원지·원단 발주 뒤 목형 확정에서 변경이 필요할 때 (변경 검토 3.6).

① 목형실 화면(판 구성)에 이 판 구성을 쓰는 고객 발주의 선발주를 보여 준다 (자재·규격·수량·상태)
② 발주 규격에 앉힐 수 없으면 목형실이 변경안 등록 → "발주 변경 처리 중" + 담당 영업 알림.
   처리 중에는 판 구성 확정을 막는다.
③ 담당 영업이 발주 상태에 맞게 처리 (안내 문구 STAGE_HINT)하고 비용을 고른다:
   고객 청구 / 영업비 / 손실 처리. 고객 발주에 연결만 하고 고객 발주 금액·원가는 바꾸지 않는다.
④ 처리 완료 → 목형실에 알림 → 판 구성 확정 → 납기 최종 확정 → 생산 확정.
재고로 돌린 시트는 비용이 아니라 재고 자산이라 여기에 넣지 않는다.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit, clock, notify
from app.core.auth.service import users_with_permission
from app.core.context import current_actor
from app.core.errors import BusinessError
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item, Layout
from app.domain.material.models import PurchaseOrder, PurchaseOrderLine, Requirement
from app.domain.sales import permissions as perm
from app.domain.sales.models import ChangeCost, SalesOrder, SalesOrderLine, SheetChange

COST_KIND = {"charge": "고객 청구", "sales": "영업비", "loss": "손실 처리"}

# 발주 줄 상태 → 담당 영업이 할 일 (3.6 ③)
STAGE_HINT = {
    "draft": "발주서 보내기 전: 발주서를 고쳐요",
    "ordered": "공급사 확약 전: 포털로 변경 요청 → 새 입고일 회신",
    "received": "공급사 확약 전: 포털로 변경 요청 → 새 입고일 회신",
    "adjust": "공급사 확약 전: 포털로 변경 요청 → 새 입고일 회신",
    "confirmed": "확약 후 출하 전: 재단했는지 확인 (재단 전 변경, 재단 후 협의 또는 그대로 입고)",
    "shipped": "출하 후: 바꿀 수 없어요. 차이에 따라 재고로 돌리거나 추가·새로 발주",
    "partial": "입고 중: 바꿀 수 없어요. 차이에 따라 재고로 돌리거나 추가·새로 발주",
    "done": "입고 완료: 바꿀 수 없어요. 차이에 따라 재고로 돌리거나 추가·새로 발주",
}


@dataclass
class Purchase:
    req: Requirement
    item: Item
    order: SalesOrder
    line: PurchaseOrderLine | None
    po: PurchaseOrder | None

    @property
    def stage(self) -> str:
        return self.line.status if self.line else "draft"

    @property
    def hint(self) -> str:
        return STAGE_HINT.get(self.stage, "")


def orders_on(db: Session, lay: Layout) -> list[SalesOrder]:
    """이 판 구성을 쓰는, 생산 확정 전 라인이 있는 고객 발주."""
    return list(
        db.scalars(
            select(SalesOrder)
            .where(
                SalesOrder.status.in_(("draft", "confirmed")),
                SalesOrder.id.in_(
                    select(SalesOrderLine.order_id).where(
                        SalesOrderLine.layout_id == lay.id,
                        SalesOrderLine.status != "cancelled",
                        SalesOrderLine.released_at.is_(None),
                    )
                ),
            )
            .order_by(SalesOrder.id)
        ).unique()
    )


def purchases(db: Session, lay: Layout) -> list[Purchase]:
    """목형실 화면에 보여 줄 원지·원단 선발주 (합지·세트는 관련 발주를 묶어서)."""
    out: list[Purchase] = []
    for o in orders_on(db, lay):
        for req in db.scalars(
            select(Requirement)
            .where(Requirement.order_id == o.id, Requirement.preorder)
            .order_by(Requirement.id)
        ):
            line = db.get(PurchaseOrderLine, req.po_line_id) if req.po_line_id else None
            po = db.get(PurchaseOrder, line.po_id) if line else None
            item = db.get(Item, req.item_id)
            assert item is not None
            out.append(Purchase(req, item, o, line, po))
    return out


def open_change(db: Session, lay: Layout) -> SheetChange | None:
    return db.scalar(
        select(SheetChange).where(SheetChange.layout_id == lay.id, SheetChange.status == "open")
    )


def _sales_reps(db: Session, lay: Layout) -> list[int]:
    ids = {o.confirmed_by for o in orders_on(db, lay) if o.confirmed_by}
    for o in orders_on(db, lay):
        if o.created_by:
            ids.add(o.created_by)
    return sorted(ids) or users_with_permission(db, perm.ORDER_EDIT)


def propose(db: Session, lay: Layout, proposal: str) -> SheetChange:
    """목형실: 발주 규격에 앉힐 수 없어 변경안 등록 → 발주 변경 처리 중 + 담당 영업 알림."""
    proposal = (proposal or "").strip()
    if not proposal:
        raise BusinessError("변경안(규격·조 수)을 넣어 주세요.")
    if lay.status != "draft":
        raise BusinessError("확정 전 판 구성에서 변경안을 등록해요.")
    if open_change(db, lay) is not None:
        raise BusinessError("이미 발주 변경 처리 중이에요.")
    ch = SheetChange(layout_id=lay.id, proposal=proposal, status="open")
    db.add(ch)
    db.flush()
    ids = _sales_reps(db, lay)
    if ids:
        notify.notify(
            db,
            "sheet.change",
            f"발주 변경 처리 필요: {lay.code} {lay.name}",
            body=f"목형실 변경안: {proposal}. 발주 상태에 맞게 처리하고 비용을 골라 주세요.",
            link=f"/masterdata/layouts/{lay.id}",
            entity="layout",
            entity_id=lay.id,
            user_ids=ids,
        )
    audit.record(db, "sheet_change", "layout", lay.id, summary=f"{lay.code} 변경안: {proposal}")
    return ch


@dataclass
class CostInput:
    order_id: int
    kind: str
    amount: Decimal
    note: str | None = None


def add_cost(
    db: Session, order: SalesOrder, c: CostInput, change: SheetChange | None = None
) -> ChangeCost:
    if c.kind not in COST_KIND:
        raise BusinessError("비용 처리는 고객 청구·영업비·손실 처리 중 하나예요.")
    if c.amount <= 0:
        raise BusinessError("비용 금액은 0보다 커야 해요. 비용이 없으면 고르지 않아요.")
    cost = ChangeCost(
        order_id=order.id,
        change_id=change.id if change else None,
        kind=c.kind,
        amount=c.amount,
        occurred_on=clock.today(),
        note=(c.note or "").strip() or None,
    )
    db.add(cost)
    db.flush()
    audit.record(
        db,
        "change_cost",
        "sales_order",
        order.id,
        summary=f"{order.code} {COST_KIND[c.kind]} {c.amount:,.0f}원 {cost.note or ''}".strip(),
    )
    return cost


def resolve(
    db: Session, ch: SheetChange, resolution: str, costs: list[CostInput] | None = None
) -> SheetChange:
    """담당 영업: 처리 완료 (태그 해제). 비용은 건마다 다르게 고를 수 있다. 목형실에 알린다."""
    if ch.status != "open":
        raise BusinessError("처리 중인 변경만 완료할 수 있어요.")
    resolution = (resolution or "").strip()
    if not resolution:
        raise BusinessError("처리 내용을 넣어 주세요.", "예: 발주서 규격 변경, 입고일 12/20로 늦춤")
    for c in costs or []:
        order = db.get(SalesOrder, c.order_id)
        if order is None:
            raise BusinessError("비용을 연결할 고객 발주를 찾을 수 없어요.")
        add_cost(db, order, c, ch)
    ch.status, ch.resolution = "done", resolution
    ch.resolved_at, ch.resolved_by = clock.now(), current_actor().user_id
    db.flush()
    ids = [ch.created_by] if ch.created_by else users_with_permission(db, "masterdata.layout.edit")
    if ids:
        notify.notify(
            db,
            "sheet.change_done",
            f"발주 변경 처리 완료: {ch.layout.code}",
            body=f"{resolution}. 판 구성을 확정해 주세요.",
            link=f"/masterdata/layouts/{ch.layout_id}",
            entity="layout",
            entity_id=ch.layout_id,
            user_ids=ids,
        )
    audit.record(db, "sheet_change_done", "layout", ch.layout_id, summary=resolution)
    return ch


def costs_of_order(db: Session, order_id: int) -> list[ChangeCost]:
    return list(
        db.scalars(
            select(ChangeCost).where(ChangeCost.order_id == order_id).order_by(ChangeCost.id)
        )
    )


def month_costs(db: Session, month: date) -> tuple[dict[str, Decimal], list[ChangeCost]]:
    """월별 세 가지 금액 (제안): (구분별 합계, 그달 비용 목록)."""
    start = month.replace(day=1)
    end = date(start.year + (start.month == 12), start.month % 12 + 1, 1)
    rows = list(
        db.scalars(
            select(ChangeCost)
            .where(ChangeCost.occurred_on >= start, ChangeCost.occurred_on < end)
            .order_by(ChangeCost.occurred_on, ChangeCost.id)
        )
    )
    sums = {k: Decimal(0) for k in COST_KIND}
    for r in rows:
        sums[r.kind] += r.amount
    return sums, rows


def _block_confirm(db: Session, lay: Layout) -> str | None:
    if open_change(db, lay) is not None:
        return "발주 변경 처리 중이라 확정할 수 없어요. 담당 영업이 처리를 마치면 확정해 주세요."
    return None


if _block_confirm not in md.LAYOUT_CONFIRM_CHECKS:
    md.LAYOUT_CONFIRM_CHECKS.append(_block_confirm)
