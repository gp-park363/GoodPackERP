"""재발주 (12/24): 지난 발주서에서 불러온다. 영업은 수량과 납기만 넣는다.

- 고객의 최근 발주서 줄(품목마다 마지막 하나)을 보여 주고, 고르면 같은 품목으로 줄을 만든다.
  판 구성·디자인은 지금 쓰는 것(판 새 버전이면 새 버전, 최신 확정 디자인)으로 넣는다.
- 단가 기본값: ① 유효한 견적의 단가(확정 견적 안: 같은 수량이면 확정 단가, 아니면 그 수량으로
  계산 / 옛 견적 줄: 그 수량 구간 단가) → ② 직전 발주서 단가. 어디서 온 값인지 함께.
- 판: 제품의 기준 판(전환 때 정한 판, 새 버전이면 새 버전), 없으면 직전 발주서 줄의 판.
- 직전 발주서 뒤 사양 차수·판 구성·디자인이 바뀌었으면 그 줄에 표시한다.
- 준비비는 발주서 줄 기본값 그대로: 디자인·목형·판이 그대로면 0원, 새로 만들면 기준 단가.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock
from app.core.errors import BusinessError
from app.domain.masterdata.models import Item, Layout
from app.domain.sales.models import (
    Design,
    Quote,
    QuoteLine,
    QuoteOption,
    QuoteOptionBox,
    SalesOrder,
    SalesOrderLine,
)


@dataclass
class Price:
    amount: Decimal
    source: str


@dataclass
class Candidate:
    line: SalesOrderLine
    order: SalesOrder
    changes: list[str] = field(default_factory=list)


def last_lines(
    db: Session, customer_id: int, *, exclude_order_id: int | None = None, limit: int = 30
) -> list[SalesOrderLine]:
    """고객의 품목마다 마지막 발주서 줄 (취소 제외, 최근 순)."""
    stmt = (
        select(SalesOrderLine)
        .join(SalesOrder, SalesOrder.id == SalesOrderLine.order_id)
        .where(
            SalesOrder.customer_id == customer_id,
            SalesOrder.status != "cancelled",
            SalesOrderLine.demand_kind == "order",
            SalesOrderLine.status != "cancelled",
        )
        .order_by(SalesOrderLine.id.desc())
    )
    if exclude_order_id is not None:
        stmt = stmt.where(SalesOrder.id != exclude_order_id)
    out: dict[int, SalesOrderLine] = {}
    for ln in db.scalars(stmt):
        if ln.item_id not in out:
            out[ln.item_id] = ln
        if len(out) >= limit:
            break
    return list(out.values())


def last_line(db: Session, customer_id: int, item_id: int) -> SalesOrderLine | None:
    return db.scalar(
        select(SalesOrderLine)
        .join(SalesOrder, SalesOrder.id == SalesOrderLine.order_id)
        .where(
            SalesOrder.customer_id == customer_id,
            SalesOrder.status != "cancelled",
            SalesOrderLine.item_id == item_id,
            SalesOrderLine.demand_kind == "order",
            SalesOrderLine.status != "cancelled",
        )
        .order_by(SalesOrderLine.id.desc())
        .limit(1)
    )


def current_design_id(db: Session, item_id: int) -> int | None:
    from app.domain.sales import service as svc  # 순환 참조 피하기

    return svc.latest_design_id(db, item_id)


def changes(db: Session, last: SalesOrderLine) -> list[str]:
    """직전 발주서 뒤 바뀐 것: 사양 차수, 판 구성(새 버전), 디자인(새 버전)."""
    item = last.item
    out: list[str] = []
    if last.spec_rev is not None and item.spec_rev != last.spec_rev:
        out.append(f"사양 {last.spec_rev}차 → {item.spec_rev}차")
    if last.layout_id and item.base_layout_id and item.base_layout_id != last.layout_id:
        old, new = db.get(Layout, last.layout_id), db.get(Layout, item.base_layout_id)
        out.append(f"판 구성 {old.code if old else ''} → {new.code if new else ''}")
    design_id = current_design_id(db, item.id)
    if last.design_id and design_id and design_id != last.design_id:
        old_d, new_d = db.get(Design, last.design_id), db.get(Design, design_id)
        out.append(
            f"디자인 {old_d.ver_label if old_d else ''} → {new_d.ver_label if new_d else ''}"
        )
    return out


def candidates(db: Session, o: SalesOrder) -> list[Candidate]:
    """발주서 화면 「지난 발주서 불러오기」 목록: 지금 발주서에 이미 있는 품목은 뺀다."""
    have = {ln.item_id for ln in o.lines if ln.status != "cancelled"}
    out: list[Candidate] = []
    for ln in last_lines(db, o.customer_id, exclude_order_id=o.id):
        if ln.item_id in have or ln.item.status == "quote" or not ln.item.is_active:
            continue
        order = db.get(SalesOrder, ln.order_id)
        assert order is not None
        out.append(Candidate(ln, order, changes(db, ln)))
    return out


def paper_check(db: Session, q: Quote, opt: QuoteOption) -> str:
    """「원자재 가격 변동 전까지」인 견적 (12/31): 안의 종이 단가가 지금 기준과 다르면 알린다."""
    from app.domain.sales import quote_sheet as qs

    if q.valid_kind != "price":
        return ""
    sizes = {"sheet": opt.size, "liner": opt.liner_size, "back": opt.back_size}
    for which, size in sizes.items():
        item = getattr(opt, f"{which}_item")
        if item and getattr(opt, f"{which}_price") != qs.sheet_unit_price(db, item, size):
            return " · 확인 필요 (종이 단가가 지금 기준과 달라요)"
    return ""


def option_price(db: Session, customer_id: int, item_id: int, qty: Decimal) -> Price | None:
    """확정 견적(확정·발주서, 유효 기한 안)의 고른 안 박스: 같은 수량이면 확정 단가,
    아니면 그 수량으로 계산한 단가. 최근 견적 먼저."""
    from app.domain.sales import quote_sheet as qs

    today: date = clock.today()
    rows = db.execute(
        select(Quote, QuoteOption, QuoteOptionBox)
        .join(QuoteOption, QuoteOption.quote_id == Quote.id)
        .join(QuoteOptionBox, QuoteOptionBox.option_id == QuoteOption.id)
        .where(
            Quote.customer_id == customer_id,
            Quote.status.in_(("confirmed", "won")),
            Quote.valid_until.is_(None) | (Quote.valid_until >= today),
            QuoteOption.chosen,
            QuoteOptionBox.item_id == item_id,
        )
        .order_by(Quote.id.desc())
    ).all()
    for q, opt, ob in rows:
        n = int(qty)
        check = paper_check(db, q, opt)
        if ob.confirmed_qty == n and ob.confirmed_price:
            return Price(ob.confirmed_price, f"견적 {q.code} 확정 단가{check}")
        price = qs.price_at(db, q, opt, ob, n)
        if price > 0:
            return Price(price, f"견적 {q.code} {n:,}개로 계산{check}")
    return None


def quote_price(db: Session, customer_id: int, item_id: int, qty: Decimal) -> Price | None:
    """유효한 견적의 단가: 확정 견적 안 먼저(option_price), 그다음 옛 견적 줄(제출·발주서,
    유효 기한 안)의 수량 이하 가장 큰 구간, 없으면 가장 작은 구간. 최근 견적 먼저."""
    from app.domain.sales import service as svc

    if (p := option_price(db, customer_id, item_id, qty)) is not None:
        return p
    today: date = clock.today()
    lines = db.scalars(
        select(QuoteLine)
        .join(Quote, Quote.id == QuoteLine.quote_id)
        .where(
            Quote.customer_id == customer_id,
            Quote.status.in_(("sent", "won")),
            Quote.valid_until.is_(None) | (Quote.valid_until >= today),
            QuoteLine.item_id == item_id,
        )
        .order_by(Quote.id.desc(), QuoteLine.id)
    )
    for ln in lines:
        tiers = sorted(ln.tiers, key=lambda t: t.qty)
        if not tiers:
            continue
        tier = next((t for t in reversed(tiers) if t.qty <= qty), tiers[0])
        price = svc.tier_price(tier)
        if price > 0:
            q = db.get(Quote, ln.quote_id)
            code = q.code if q else ""
            return Price(price, f"견적 {code} {tier.qty:,}개 구간")
    return None


def default_price(db: Session, customer_id: int, item_id: int, qty: Decimal) -> Price | None:
    """① 유효한 견적의 그 수량 구간 단가 → ② 직전 발주서 단가."""
    p = quote_price(db, customer_id, item_id, qty)
    if p is not None:
        return p
    last = last_line(db, customer_id, item_id)
    if last is not None and last.unit_price > 0:
        order = db.get(SalesOrder, last.order_id)
        return Price(last.unit_price, f"직전 발주서 {order.code if order else ''}")
    return None


@dataclass
class Pick:
    line_id: int
    qty: Decimal
    due_date: date | None = None


def add_from_last(
    db: Session, o: SalesOrder, picks: list[Pick]
) -> list[tuple[SalesOrderLine, str]]:
    """고른 지난 발주서 줄로 발주서 줄을 만든다. (만든 줄, 단가 출처) 목록."""
    from app.domain.sales import service as svc

    if not picks:
        raise BusinessError("불러올 품목을 고르고 수량을 넣어 주세요.")
    out: list[tuple[SalesOrderLine, str]] = []
    for p in picks:
        last = db.get(SalesOrderLine, p.line_id)
        order = db.get(SalesOrder, last.order_id) if last else None
        if last is None or order is None or order.customer_id != o.customer_id:
            raise BusinessError("고른 지난 발주서 줄을 찾을 수 없어요. 화면을 새로 고쳐 주세요.")
        if p.qty <= 0:
            raise BusinessError(f"{last.item.name}의 수량을 넣어 주세요.")
        item: Item = last.item
        price = default_price(db, o.customer_id, item.id, p.qty)
        line = svc.add_order_line(
            db,
            o,
            {
                "item_id": item.id,
                "qty": p.qty,
                "unit_price": price.amount if price else None,
                "due_date": p.due_date,
                "layout_id": item.base_layout_id or last.layout_id,
                "design_id": current_design_id(db, item.id),
                "ctp": last.ctp,
            },
        )
        out.append((line, price.source if price else "단가 없음"))
    return out
