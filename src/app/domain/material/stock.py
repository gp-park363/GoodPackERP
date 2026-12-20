"""재고 위치·이동 (12/14): 창고 → 위치(A01, A02 …) → Lot.

- 완제품은 끝난 공정의 '완료 재고' 위치에 먼저 쌓인다 (MES).
- 출하팀 등이 재고를 보고 필요할 때 다른 위치로 옮긴다. Lot 단위로 옮기고 이력을 남긴다.
- 외주처가 보관 중인 재고(holder_partner)는 여기서 옮기지 않는다 (외주 반입·직납 흐름).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata.models import Item, Location, Warehouse
from app.domain.material.models import StockLot, StockMove

UNPLACED = 0  # 위치 필터: 위치 없는 재고


@dataclass
class StockFilter:
    warehouse_id: int | None = None
    location_id: int | None = None  # UNPLACED(0) = 위치 없음
    category: str | None = None
    q: str | None = None


def locations(db: Session) -> list[Location]:
    return list(
        db.scalars(
            select(Location)
            .join(Warehouse, Location.warehouse_id == Warehouse.id)
            .where(Location.is_active.is_(True), Warehouse.is_active.is_(True))
            .where(Warehouse.kind == "internal")
            .order_by(Location.full_code)
        )
    )


def warehouses(db: Session) -> list[Warehouse]:
    return list(
        db.scalars(
            select(Warehouse)
            .where(Warehouse.is_active.is_(True), Warehouse.kind == "internal")
            .order_by(Warehouse.code)
        )
    )


def lots(db: Session, f: StockFilter, limit: int = 500) -> list[StockLot]:
    """사내 재고 Lot (수량 > 0), 위치·품목 순."""
    stmt = (
        select(StockLot)
        .join(Item, StockLot.item_id == Item.id)
        .outerjoin(Location, StockLot.location_id == Location.id)
        .where(StockLot.qty > 0, StockLot.holder_partner_id.is_(None))
    )
    if f.location_id == UNPLACED:
        stmt = stmt.where(StockLot.location_id.is_(None))
    elif f.location_id:
        stmt = stmt.where(StockLot.location_id == f.location_id)
    elif f.warehouse_id:
        stmt = stmt.where(Location.warehouse_id == f.warehouse_id)
    if f.category:
        stmt = stmt.where(Item.category == f.category)
    if f.q and (m := re.fullmatch(r"\s*(\d+)\s*[×xX*]\s*(\d+)\s*", f.q)):  # 규격으로 찾기
        stmt = stmt.where(
            StockLot.sheet_length == int(m.group(1)), StockLot.sheet_width == int(m.group(2))
        )
    elif f.q:
        like = f"%{f.q.strip()}%"
        stmt = stmt.where(
            Item.name.ilike(like) | Item.code.ilike(like) | StockLot.lot_no.ilike(like)
        )
    return list(
        db.scalars(
            stmt.order_by(
                Location.full_code.nulls_first(),
                Item.code,
                StockLot.sheet_length,
                StockLot.sheet_width,
                StockLot.id,
            ).limit(limit)
        )
    )


def move(
    db: Session, lot_ids: Sequence[int], to_location_id: int, note: str | None = None
) -> list[StockMove]:
    """Lot을 다른 위치로 옮긴다 (Lot 전체). 같은 위치면 건너뛴다."""
    to = db.get(Location, to_location_id)
    if to is None or not to.is_active or to.warehouse.kind != "internal":
        raise NotFoundError("옮길 위치를 골라 주세요.")
    if not lot_ids:
        raise BusinessError("옮길 Lot을 골라 주세요.")
    note = (note or "").strip() or None
    out = []
    for lot_id in lot_ids:
        lot = db.get(StockLot, lot_id)
        if lot is None or lot.qty <= 0:
            raise NotFoundError("재고 Lot을 찾을 수 없어요.")
        if lot.holder_partner_id is not None:
            raise BusinessError(f"{lot.lot_no}은(는) 외주처 보관 재고라 여기서 옮기지 않아요.")
        if lot.location_id == to.id:
            continue
        mv = StockMove(
            lot_id=lot.id,
            from_location_id=lot.location_id,
            to_location_id=to.id,
            qty=lot.qty,
            note=note,
        )
        before = lot.location.label if lot.location else "위치 없음"
        lot.location_id = to.id
        db.add(mv)
        out.append(mv)
        audit.record(
            db,
            "move",
            "stock_lot",
            lot.id,
            summary=f"{lot.lot_no} {lot.item.name} {lot.qty:,.0f}{lot.item.base_unit} "
            f"{before} → {to.label}",
        )
    db.flush()
    for mv in out:
        db.refresh(mv)
    return out


def recent_moves(db: Session, limit: int = 30, lot_id: int | None = None) -> list[StockMove]:
    stmt = select(StockMove)
    if lot_id:
        stmt = stmt.where(StockMove.lot_id == lot_id)
    return list(db.scalars(stmt.order_by(StockMove.id.desc()).limit(limit)))
