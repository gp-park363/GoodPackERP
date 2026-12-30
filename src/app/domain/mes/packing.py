"""포장 정보와 파렛트 (12/23).

- 포장은 공정이 아니다 (12/23 수정). 마지막 공정에서 포장 정보를 최종 입력한다.
  · 접착·조립이 마지막(사내): 그 실적 화면에서 파렛트마다 입력, 양품 = 파렛트 합계.
  · 탈지가 마지막(사내): Split 뒤 품목별(개체 Lot)로 입력, 파렛트 합계 = 그 품목 양품.
  · 상위 박스에 투입되는 속지(구성품 소요)는 입력하지 않는다 (박스와 같이 포장).
  · 외주로 끝나는 공정(싸바리 등)은 입력하지 않는다. 파렛트는 파렛트 재고에서 그 외주처로
    출고(용도: 외주 공정용·고객 납품용)한다.
- 파렛트마다 박스 입수(EA/박스)·박스 수·낱개, 쓴 파렛트 종류, 포장된 장·폭·고.
  박스 입수·파렛트당 박스 수·파렛트 기본값은 제품 정보의 포장단위
  (박스당 개수·파렛트당 박스 수·기준 파렛트).
- 쓴 파렛트는 종류별로 재고에서 빠진다(포장 사용). 입고·출고·조정은 파렛트 재고 화면에서.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.core import audit, clock
from app.core.errors import BusinessError
from app.domain.masterdata.models import Item, PalletType, Partner
from app.domain.mes import service as mes
from app.domain.mes.models import PackPallet, PalletMove, PieceLot, WorkResult
from app.domain.production.models import Job, JobItem, WorkOrder

PACK = "OP08"
ZERO = Decimal(0)

MOVE_KIND = {"in": "입고", "out": "출고", "use": "포장 사용", "adjust": "조정"}
# 출고 용도 (12/23): 외주처가 포장하는 공정(싸바리 등)에는 파렛트를 출고만 한다
PURPOSE = {"customer": "고객 납품용", "outsource": "외주 공정용", "return": "반납", "etc": "기타"}
# 재고에 더하는 부호 (조정은 수량 자체가 ±)
_SIGN = {"in": 1, "out": -1, "use": -1, "adjust": 1}


def is_sold(db: Session, piece: PieceLot) -> bool:
    """고객 발주 품목인가 (상위 박스에 투입되는 구성품 소요가 아닌가)."""
    ji = db.scalar(
        select(JobItem).where(
            JobItem.job_id == piece.job_id,
            JobItem.item_id == piece.item_id,
            JobItem.order_line_id == piece.order_line_id,
        )
    )
    return ji is None or ji.demand_kind != "bom"


def needs_pack(db: Session, wo: WorkOrder) -> bool:
    """이 작업지시 실적에서 포장 정보를 넣는가: 사내 마지막 공정(Split 뒤)이고 고객 발주 품목.
    예전 라우팅으로 만든 포장(OP08) 작업지시도 그 화면에서 넣는다."""
    if wo.is_outsourced:
        return False
    if wo.process_code == PACK:
        return True
    piece = mes.piece_of(db, wo)
    return piece is not None and mes.next_wo(db, wo) is None and is_sold(db, piece)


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
    purpose: str | None = None,
) -> PalletMove:
    """입고·출고·조정 (포장 사용은 포장 정보 입력에서만). 출고는 용도를 받는다."""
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
    purpose = purpose or None
    if kind == "out":
        if purpose not in PURPOSE:
            raise BusinessError("출고 용도를 골라 주세요 (고객 납품용·외주 공정용·반납·기타).")
        if purpose == "outsource" and partner_id is None:
            raise BusinessError("외주 공정용 출고는 받는 외주처를 골라 주세요.")
    else:
        purpose = None
    mv = PalletMove(
        pallet_type_id=pt.id,
        moved_on=on or clock.today(),
        kind=kind,
        qty=qty,
        partner_id=partner_id,
        purpose=purpose,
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
        else f"{pt.code} {pt.name} {MOVE_KIND[kind]} {qty:,}"
        + (f" ({PURPOSE[purpose]})" if purpose else ""),
    )  # fmt: skip
    return mv


def signed_qty(mv: PalletMove) -> int:
    return _SIGN[mv.kind] * mv.qty


# ================================================================ 포장 정보 (마지막 공정)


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


def defaults(item: Item) -> tuple[int | None, int | None, int | None]:
    """제품 정보의 포장단위 (박스 입수, 파렛트당 박스 수, 기준 파렛트 id) (12/25)."""
    return item.bundle_qty, item.pallet_bundles, item.base_pallet_id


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


def _save_pallets(
    db: Session,
    wo: WorkOrder,
    res: WorkResult,
    piece: PieceLot | None,
    rows: list[PalletRow],
    pts: dict[int, PalletType],
) -> list[str]:
    """파렛트를 남기고 쓴 파렛트를 재고에서 뺀다. 경고(재고 부족)를 돌려준다."""
    base = piece.code if piece is not None else wo.code
    item_id = piece.item_id if piece is not None else mes.job_of(db, wo).items[0].item_id
    seq = len(pallets_of(db, wo.id, piece.id if piece else None))
    used: Counter[int] = Counter()
    for r in rows:
        for _ in range(r.count):
            seq += 1
            db.add(
                PackPallet(
                    code=f"{base}-P{seq:02d}",
                    work_order_id=wo.id,
                    result_id=res.id,
                    piece_lot_id=piece.id if piece else None,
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
    warnings: list[str] = []
    before = stock(db)
    for tid, n in used.items():
        db.add(
            PalletMove(
                pallet_type_id=tid,
                moved_on=clock.today(),
                kind="use",
                qty=n,
                work_order_id=wo.id,
                note=f"{base} 포장",
            )
        )
        left = before.get(tid, 0) - n
        if left < 0:
            warnings.append(
                f"파렛트 {pts[tid].name} 재고가 {left:,}개예요. 파렛트 재고에서 입고를 넣어 주세요"
            )
    db.flush()
    audit.record(
        db,
        "pack",
        "work_order",
        wo.id,
        summary=f"{base} 파렛트 {sum(used.values())}개 "
        + ", ".join(f"{pts[t].name} {n}" for t, n in used.items())
        + f" · {sum(r.qty_each * r.count for r in rows):,}EA",
    )
    return warnings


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
    """마지막 공정(접착·조립) 실적 마감 + 포장 정보: 파렛트 줄로 양품을 계산해 실적을 넣고,
    파렛트를 남기고, 파렛트 재고를 뺀다.

    중간 실적을 나눠 넣었으면(12/23) 파렛트는 전체 양품을 담는다.
    이번 몫 = 파렛트 합계 − 넣은 양품."""
    if not needs_pack(db, wo):
        raise BusinessError("포장 정보를 넣는 공정이 아니에요.", "사내 마지막 공정에서 넣어요.")
    pts = check_rows(db, rows)
    packed = Decimal(sum(r.qty_each * r.count for r in rows))
    done = mes.totals(db, wo)
    before = done.good_qty if done else ZERO
    good = packed - before
    if good < 0:
        raise BusinessError(
            f"파렛트 합계 {packed:,.0f}EA가 이미 넣은 양품 {before:,.0f}EA보다 적어요.",
            "파렛트는 이 공정 양품 전체를 담아요.",
        )
    carry = done.carry if done else ZERO  # 앞서 투입하고 아직 처리하지 않은 수량
    res, warnings = mes.record_result(
        db,
        wo,
        actor,
        input_qty=max(good + defect_qty - carry, ZERO),
        good_qty=good,
        defect_qty=defect_qty,
        defect_reason=defect_reason,
        equipment_id=equipment_id,
        note=note,
        lot_nos=lot_nos or (),
    )
    warnings += _save_pallets(db, wo, res, mes.piece_of(db, wo), rows, pts)
    return res, warnings


# ---------------------------------------------------------------- 탈지가 마지막 공정


def _job(db: Session, piece: PieceLot) -> Job:
    job = db.get(Job, piece.job_id)
    assert job is not None
    return job


def awaiting_pack(db: Session, piece: PieceLot) -> bool:
    """탈지(사내 Split)로 끝난 고객 발주 품목인데 포장 정보가 아직 없다."""
    if piece.status != "stocked" or piece.holder_partner_id is not None:
        return False
    swo = mes.split_wo(_job(db, piece))
    if swo is None or swo.is_outsourced or not is_sold(db, piece):
        return False
    return not db.scalar(select(PackPallet.id).where(PackPallet.piece_lot_id == piece.id))


def pending(db: Session, job_id: int | None = None) -> list[PieceLot]:
    """포장 정보 입력 대기 (탈지가 마지막 공정인 품목)."""
    stmt = select(PieceLot).where(
        PieceLot.status == "stocked", PieceLot.holder_partner_id.is_(None)
    )
    if job_id is not None:
        stmt = stmt.where(PieceLot.job_id == job_id)
    return [p for p in db.scalars(stmt.order_by(PieceLot.id)) if awaiting_pack(db, p)]


def pack_piece(db: Session, piece: PieceLot, rows: list[PalletRow]) -> list[str]:
    """탈지가 마지막 공정: Split 뒤 품목별 포장 정보. 파렛트 합계 = 그 품목 양품."""
    if not awaiting_pack(db, piece):
        raise BusinessError("포장 정보를 넣을 품목이 아니에요.", "이미 넣었거나 뒤 공정이 있어요.")
    pts = check_rows(db, rows)
    total = sum(r.qty_each * r.count for r in rows)
    if total != piece.qty:
        raise BusinessError(
            f"파렛트 합계 {total:,}EA가 양품 {piece.qty:,.0f}EA와 달라요.",
            "박스 수·낱개를 확인해 주세요.",
        )
    job = _job(db, piece)
    swo = mes.split_wo(job)
    res = mes.result_of(db, swo) if swo else None
    assert swo is not None and res is not None
    return _save_pallets(db, swo, res, piece, rows, pts)


def pallets_of(db: Session, wo_id: int, piece_id: int | None = None) -> list[PackPallet]:
    stmt = select(PackPallet).where(PackPallet.work_order_id == wo_id)
    if piece_id is not None:
        stmt = stmt.where(PackPallet.piece_lot_id == piece_id)
    return list(db.scalars(stmt.order_by(PackPallet.seq)))


def piece_pallets(db: Session, piece_id: int) -> list[PackPallet]:
    return list(
        db.scalars(
            select(PackPallet).where(PackPallet.piece_lot_id == piece_id).order_by(PackPallet.seq)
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


# ================================================================ 출하·회수 (12/23)


@dataclass
class LinePallets:
    """출하 줄 하나에 실리는 파렛트: 할당한 완제품 Lot의 포장 파렛트.
    partial = Lot 일부만 나간다 (파렛트를 나눠 실을 수 있음)."""

    pallets: list[PackPallet]
    partial: bool

    @property
    def summary(self) -> str:
        """거래명세서 비고: '파렛트 KCC 목재 2 · 플라스틱 1'."""
        n = Counter(p.pallet_type.name if p.pallet_type else "파렛트" for p in self.pallets)
        if not n:
            return ""
        return (
            "파렛트 "
            + " · ".join(f"{k} {v}" for k, v in n.items())
            + (" (일부)" if self.partial else "")
        )


def shipment_pallets(db: Session, sh: Any) -> dict[int, LinePallets]:
    """출하 줄 id → 실을 파렛트 (포장 정보가 있는 Lot만)."""
    out: dict[int, LinePallets] = {}
    for sl in sh.lines:
        pallets: list[PackPallet] = []
        partial = False
        for pick in sl.picks:
            piece = db.scalar(select(PieceLot).where(PieceLot.code == pick.lot.lot_no))
            if piece is None:
                continue
            ps = piece_pallets(db, piece.id)
            if ps and pick.qty < sum((p.qty for p in ps), ZERO):
                partial = True
            pallets += ps
        if pallets:
            out[sl.id] = LinePallets(pallets, partial)
    return out


def shipped_pallets(db: Session, sh: Any) -> Counter[int]:
    """출하로 나간 파렛트 수 (종류별)."""
    n: Counter[int] = Counter()
    for lp in shipment_pallets(db, sh).values():
        for p in lp.pallets:
            if p.pallet_type_id:
                n[p.pallet_type_id] += 1
    return n


def returned_pallets(db: Session, shipment_id: int) -> Counter[int]:
    """그 출하로 나간 파렛트 중 회수 입고한 수 (종류별)."""
    n: Counter[int] = Counter()
    for mv in db.scalars(
        select(PalletMove).where(PalletMove.shipment_id == shipment_id, PalletMove.kind == "in")
    ):
        n[mv.pallet_type_id] += mv.qty
    return n


@dataclass
class ReturnRow:
    """회수 대상 파렛트: 출하 건 × 종류별 나간·회수·남은 수."""

    pallet_type: PalletType
    shipped: int
    returned: int

    @property
    def left(self) -> int:
        return max(self.shipped - self.returned, 0)


def return_rows(db: Session, sh: Any) -> list[ReturnRow]:
    """출하 건의 회수 대상 파렛트 (회수 대상 종류만)."""
    shipped, back = shipped_pallets(db, sh), returned_pallets(db, sh.id)
    rows = []
    for tid in sorted(set(shipped) | set(back)):
        pt = db.get(PalletType, tid)
        if pt is not None and pt.returnable:
            rows.append(ReturnRow(pt, shipped.get(tid, 0), back.get(tid, 0)))
    return rows


def add_return(
    db: Session,
    sh: Any,
    pallet_type_id: int,
    qty: int,
    *,
    on: date | None = None,
    note: str | None = None,
) -> PalletMove:
    """출하 건의 파렛트 회수 입고 (12/23): 고객이 돌려준 파렛트를 재고로 넣고 출하에 연결한다."""
    if sh.status != "confirmed":
        raise BusinessError("출하 확정한 건만 회수 입고해요.")
    pt = db.get(PalletType, pallet_type_id)
    if pt is None:
        raise BusinessError("파렛트 종류를 골라 주세요.")
    if qty <= 0:
        raise BusinessError("회수 수량은 0보다 커야 해요.")
    row = next((r for r in return_rows(db, sh) if r.pallet_type.id == pt.id), None)
    if row is not None and qty > row.left:
        raise BusinessError(
            f"{pt.name}은(는) {row.left}개만 남았어요 (나감 {row.shipped} · 회수 {row.returned})."
        )
    mv = PalletMove(
        pallet_type_id=pt.id,
        moved_on=on or clock.today(),
        kind="in",
        qty=qty,
        shipment_id=sh.id,
        note=((note or "").strip() or None) or f"{sh.code} 회수",
    )
    db.add(mv)
    db.flush()
    audit.record(
        db, "pallet_return", "pallet_type", pt.id, summary=f"{sh.code} {pt.name} {qty}개 회수"
    )
    return mv


@dataclass
class Outstanding:
    shipment: Any
    rows: list[ReturnRow]


def outstanding(db: Session, limit: int = 200) -> list[Outstanding]:
    """회수 대기: 확정한 출하 중 회수 대상 파렛트가 덜 돌아온 것 (오래된 것부터)."""
    from app.domain.shipping.models import Shipment

    if not db.scalar(select(PalletType.id).where(PalletType.returnable).limit(1)):
        return []
    out = []
    for sh in db.scalars(
        select(Shipment)
        .where(Shipment.status == "confirmed")
        .order_by(Shipment.ship_date.desc(), Shipment.id.desc())
        .limit(limit)
    ):
        rows = [r for r in return_rows(db, sh) if r.left > 0]
        if rows:
            out.append(Outstanding(sh, rows))
    return sorted(out, key=lambda o: (o.shipment.ship_date, o.shipment.id))
