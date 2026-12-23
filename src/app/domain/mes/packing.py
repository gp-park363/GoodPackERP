"""포장 실적과 파렛트 (12/23).

- 마지막 공정은 항상 포장(OP08): 탈지 > 포장, 접착 > 포장, 조립 > 포장.
- 포장 실적은 다 끝난 뒤 한 번에 넣는다: 파렛트마다 박스 입수(EA/박스)·박스 수·낱개,
  쓴 파렛트 종류, 포장된 장·폭·고. 양품 = 박스 수 × 입수 + 낱개의 합 (불량은 따로).
- 박스 입수·파렛트당 박스 수의 기본값은 제품 정보(결속단위 EA/속·파레트 적재수 속).
- 쓴 파렛트는 종류별로 재고에서 빠진다(포장 사용). 입고·출고·조정은 파렛트 재고 화면에서.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.core import audit, clock
from app.core.errors import BusinessError
from app.domain.masterdata.models import Item, PalletType, Partner
from app.domain.mes import service as mes
from app.domain.mes.models import PackPallet, PalletMove, WorkResult
from app.domain.production.models import WorkOrder

PACK = "OP08"
ZERO = Decimal(0)

MOVE_KIND = {"in": "입고", "out": "출고", "use": "포장 사용", "adjust": "조정"}
# 재고에 더하는 부호 (조정은 수량 자체가 ±)
_SIGN = {"in": 1, "out": -1, "use": -1, "adjust": 1}


def is_pack(wo: WorkOrder) -> bool:
    return wo.process_code == PACK


# ================================================================ 파렛트 재고


def stock(db: Session) -> dict[int, int]:
    """파렛트 종류별 지금 재고."""
    signed = case(
        (PalletMove.kind.in_(("out", "use")), -PalletMove.qty),
        else_=PalletMove.qty,
    )
    rows = db.execute(
        select(PalletMove.pallet_type_id, func.sum(signed)).group_by(PalletMove.pallet_type_id)
    )
    return {tid: int(n or 0) for tid, n in rows}


def types(db: Session, *, active_only: bool = True) -> list[PalletType]:
    stmt = select(PalletType).order_by(PalletType.code)
    if active_only:
        stmt = stmt.where(PalletType.is_active.is_(True))
    return list(db.scalars(stmt))


def moves(db: Session, pallet_type_id: int | None = None, limit: int = 100) -> list[PalletMove]:
    stmt = select(PalletMove).order_by(PalletMove.moved_on.desc(), PalletMove.id.desc())
    if pallet_type_id is not None:
        stmt = stmt.where(PalletMove.pallet_type_id == pallet_type_id)
    return list(db.scalars(stmt.limit(limit)))


def add_move(
    db: Session,
    pallet_type_id: int,
    kind: str,
    qty: int,
    *,
    on: date | None = None,
    partner_id: int | None = None,
    note: str | None = None,
) -> PalletMove:
    """입고·출고·조정 (포장 사용은 포장 실적에서만)."""
    if kind not in ("in", "out", "adjust"):
        raise BusinessError("입고·출고·조정 중에서 골라 주세요.")
    pt = db.get(PalletType, pallet_type_id)
    if pt is None:
        raise BusinessError("파렛트 종류를 골라 주세요.")
    note = (note or "").strip() or None
    if kind == "adjust":
        if qty == 0:
            raise BusinessError("조정 수량을 넣어 주세요 (줄이면 음수).")
        if not note:
            raise BusinessError("조정 사유를 넣어 주세요.")
    elif qty <= 0:
        raise BusinessError("수량은 0보다 커야 해요.")
    if partner_id is not None and db.get(Partner, partner_id) is None:
        raise BusinessError("거래처를 다시 골라 주세요.")
    mv = PalletMove(
        pallet_type_id=pt.id,
        moved_on=on or clock.today(),
        kind=kind,
        qty=qty,
        partner_id=partner_id,
        note=note,
    )
    db.add(mv)
    db.flush()
    audit.record(
        db,
        f"pallet_{kind}",
        "pallet_type",
        pt.id,
        summary=f"{pt.code} {pt.name} {MOVE_KIND[kind]} {qty:+,}" if kind == "adjust"
        else f"{pt.code} {pt.name} {MOVE_KIND[kind]} {qty:,}",
    )  # fmt: skip
    return mv


def signed_qty(mv: PalletMove) -> int:
    return _SIGN[mv.kind] * mv.qty


# ================================================================ 포장 실적


@dataclass
class PalletRow:
    """포장 화면 한 줄 = 같은 구성의 파렛트 count개."""

    pallet_type_id: int | None
    box_qty: int  # 한 박스에 몇 개
    boxes: int  # 파렛트당 박스 수
    length: int | None
    width: int | None
    height: int | None
    loose: int = 0  # 박스에 못 채운 낱개 (끝수)
    count: int = 1  # 같은 구성 파렛트 수

    @property
    def qty_each(self) -> int:
        return self.boxes * self.box_qty + self.loose


def defaults(item: Item) -> tuple[int | None, int | None]:
    """제품 정보의 (박스 입수, 파렛트당 박스 수): 결속단위(EA/속)·파레트 적재수(속)."""
    return item.bundle_qty, item.pallet_bundles


def check_rows(db: Session, rows: list[PalletRow]) -> dict[int, PalletType]:
    if not rows:
        raise BusinessError("포장한 파렛트를 한 줄 이상 넣어 주세요.")
    found: dict[int, PalletType] = {}
    for i, r in enumerate(rows, start=1):
        where = f"{i}번째 줄"
        pt = db.get(PalletType, r.pallet_type_id) if r.pallet_type_id else None
        if pt is None:
            raise BusinessError(f"{where}: 어떤 파렛트를 썼는지 골라 주세요.")
        if r.count < 1:
            raise BusinessError(f"{where}: 파렛트 수는 1 이상이어야 해요.")
        if r.box_qty <= 0:
            raise BusinessError(f"{where}: 박스 입수(한 박스에 몇 개)를 넣어 주세요.")
        if r.boxes < 0 or r.loose < 0:
            raise BusinessError(f"{where}: 박스 수·낱개를 확인해 주세요.")
        if r.qty_each <= 0:
            raise BusinessError(f"{where}: 박스 수나 낱개를 넣어 주세요.")
        if not (r.length and r.width and r.height) or min(r.length, r.width, r.height) <= 0:
            raise BusinessError(f"{where}: 포장된 장·폭·고(mm)를 넣어 주세요.")
        found[pt.id] = pt
    return found


def record_packing(
    db: Session,
    wo: WorkOrder,
    actor: mes.Actor,
    rows: list[PalletRow],
    *,
    defect_qty: Decimal = ZERO,
    defect_reason: str | None = None,
    equipment_id: int | None = None,
    note: str | None = None,
    lot_nos: list[str] | None = None,
) -> tuple[WorkResult, list[str]]:
    """포장 실적 확정: 파렛트 줄로 양품을 계산해 실적을 넣고, 파렛트를 남기고,
    파렛트 재고를 뺀다."""
    if not is_pack(wo):
        raise BusinessError("포장 공정 작업지시가 아니에요.")
    pts = check_rows(db, rows)
    good = Decimal(sum(r.qty_each * r.count for r in rows))
    res, warnings = mes.record_result(
        db,
        wo,
        actor,
        input_qty=good + defect_qty,
        good_qty=good,
        defect_qty=defect_qty,
        defect_reason=defect_reason,
        equipment_id=equipment_id,
        note=note,
        lot_nos=lot_nos or (),
    )
    piece = mes.piece_of(db, wo)
    base = piece.code if piece is not None else wo.code
    item_id = piece.item_id if piece is not None else mes.job_of(db, wo).items[0].item_id
    seq = 0
    used: Counter[int] = Counter()
    for r in rows:
        for _ in range(r.count):
            seq += 1
            db.add(
                PackPallet(
                    code=f"{base}-P{seq:02d}",
                    work_order_id=wo.id,
                    result_id=res.id,
                    seq=seq,
                    item_id=item_id,
                    pallet_type_id=r.pallet_type_id,
                    box_qty=r.box_qty,
                    boxes=r.boxes,
                    loose=r.loose,
                    qty=Decimal(r.qty_each),
                    length=r.length,
                    width=r.width,
                    height=r.height,
                )
            )
        used[r.pallet_type_id or 0] += r.count
    # 사외(외주처) 포장은 외주처 파렛트라 우리 재고를 빼지 않는다
    if not wo.is_outsourced:
        before = stock(db)
        for tid, n in used.items():
            db.add(
                PalletMove(
                    pallet_type_id=tid,
                    moved_on=clock.today(),
                    kind="use",
                    qty=n,
                    work_order_id=wo.id,
                    note=f"{wo.code} 포장",
                )
            )
            left = before.get(tid, 0) - n
            if left < 0:
                warnings.append(
                    f"파렛트 {pts[tid].name} 재고가 {left:,}개예요. "
                    "파렛트 재고에서 입고를 넣어 주세요"
                )
    db.flush()
    audit.record(
        db,
        "pack",
        "work_order",
        wo.id,
        summary=f"{wo.code} 파렛트 {seq}개 "
        + ", ".join(f"{pts[t].name} {n}" for t, n in used.items())
        + f" · {good:,.0f}EA",
    )
    return res, warnings


def pallets_of(db: Session, wo_id: int) -> list[PackPallet]:
    return list(
        db.scalars(
            select(PackPallet).where(PackPallet.work_order_id == wo_id).order_by(PackPallet.seq)
        )
    )


@dataclass
class PackSummary:
    pallets: int
    boxes: int
    loose: int
    qty: Decimal


def summary(pallets: list[PackPallet]) -> PackSummary | None:
    if not pallets:
        return None
    return PackSummary(
        len(pallets),
        sum(p.boxes for p in pallets),
        sum(p.loose for p in pallets),
        sum((p.qty for p in pallets), ZERO),
    )
