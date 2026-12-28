"""판배열 ↔ 목형·판 (12/17): 판 구성 하나에 칸마다 목형·판 하나, 같은 목형·판을 여러
판배열이 함께 쓴다 (n : 1).

칸 (kind, 세부 공정):
- ("MD", None) 목형: 판배열마다 하나
- ("MT", 세부 공정) 박·형압판: 품목 공정 중 박·형압 후가공(금박·은박·형압 …)마다 하나
- ("MP", None) 수지판: 플렉소 인쇄이고 수지판을 회사가 공급할 때 하나

같은 고객의 목형·판(또는 고객 없는 범용)만 연결한다. 폐기한 목형·판은 빈 칸으로 본다.
새 버전 판배열은 연결을 이어받고 목형실이 바꿀 수 있다 (masterdata.service.new_layout_version).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit
from app.core.errors import BusinessError
from app.domain.masterdata.models import (
    Asset,
    Item,
    Layout,
    LayoutTool,
    ProcessDetail,
    RoutingLine,
)

FOIL_PROCESS = "OP03"
# 박·형압판이 필요한 후가공 세부 공정 (sales.rules.FOIL_DETAILS와 같다)
FOIL_DETAILS = ("GOLD", "SILVER", "COLOR", "HOLO", "PRESS", "EMBOSS", "FOIL_PRESS")
KIND_LABEL = {"MD": "목형", "MT": "박·형압판", "MP": "수지판"}

SlotKey = tuple[str, int | None]


@dataclass
class Slot:
    kind: str
    detail: ProcessDetail | None
    link: LayoutTool | None
    required: bool = True

    @property
    def key(self) -> SlotKey:
        return (self.kind, self.detail.id if self.detail else None)

    @property
    def label(self) -> str:
        base = KIND_LABEL[self.kind]
        return f"{base} · {self.detail.name}" if self.detail else base

    @property
    def asset(self) -> Asset | None:
        a = self.link.asset if self.link else None
        return a if a is not None and a.status != "disposed" else None


def needed(db: Session, lay: Layout) -> list[SlotKey]:
    """판이 쓰는 칸: 목형 + 박·형압 후가공 세부 공정마다 + 수지판(플렉소, 회사 공급).
    후가공·인쇄는 판 사양 (판의 공정 줄, 12/24 판 먼저 구조)."""
    keys: list[SlotKey] = [("MD", None)]
    details = db.scalars(
        select(ProcessDetail)
        .join(RoutingLine, RoutingLine.process_detail_id == ProcessDetail.id)
        .where(
            RoutingLine.layout_id == lay.id,
            RoutingLine.process_code == FOIL_PROCESS,
            ProcessDetail.code.in_(FOIL_DETAILS),
        )
        .order_by(ProcessDetail.id)
    ).unique()
    keys += [("MT", d.id) for d in details]
    if lay.print_method == "flexo" and lay.resin_plate_supply != "partner":
        keys.append(("MP", None))
    return keys


def layout_items(lay: Layout) -> list[Item]:
    return [ln.item for ln in lay.lines]


def links(db: Session, layout_id: int) -> list[LayoutTool]:
    return list(
        db.scalars(
            select(LayoutTool)
            .where(LayoutTool.layout_id == layout_id)
            .order_by(LayoutTool.kind, LayoutTool.process_detail_id.nulls_first())
        ).unique()
    )


def tool(db: Session, layout_id: int, kind: str, detail_id: int | None = None) -> Asset | None:
    """그 칸에 연결된 쓸 수 있는 목형·판 (폐기 아님). 박·형압판은 세부 공정 칸 → 세부 공정 없는
    칸(모든 박·형압에 공통) 순."""
    by = {(lt.kind, lt.process_detail_id): lt for lt in links(db, layout_id)}
    for key in ((kind, detail_id), (kind, None)) if detail_id else ((kind, None),):
        lt = by.get(key)
        if lt is not None and lt.asset.status != "disposed" and lt.asset.is_active:
            return lt.asset
    return None


def missing(db: Session, layout_id: int, keys: Iterable[SlotKey]) -> list[SlotKey]:
    return [k for k in keys if tool(db, layout_id, *k) is None]


def slots(db: Session, lay: Layout) -> list[Slot]:
    """판배열 화면: 필요한 칸 + 연결은 있지만 지금 품목에 필요 없는 칸."""
    by = {(lt.kind, lt.process_detail_id): lt for lt in links(db, lay.id)}
    keys = needed(db, lay)
    out = [Slot(k[0], db.get(ProcessDetail, k[1]) if k[1] else None, by.pop(k, None)) for k in keys]
    out += [
        Slot(k[0], db.get(ProcessDetail, k[1]) if k[1] else None, lt, required=False)
        for k, lt in by.items()
    ]
    return out


def candidates(db: Session, lay: Layout, kind: str) -> list[Asset]:
    """연결할 수 있는 목형·판: 같은 구분, 같은 고객(또는 범용), 폐기 아님."""
    return list(
        db.scalars(
            select(Asset)
            .where(
                Asset.kind == kind,
                Asset.status != "disposed",
                Asset.is_active.is_(True),
                Asset.customer_id.is_(None) | (Asset.customer_id == lay.customer_id),
            )
            .order_by(Asset.code)
        )
    )


def link(db: Session, lay: Layout, asset: Asset, detail_id: int | None = None) -> LayoutTool:
    """판배열 칸에 목형·판 연결. 칸에 이미 있으면 바꾼다 (이력 남음)."""
    if asset.status == "disposed":
        raise BusinessError(f"{asset.code}은(는) 폐기한 것이에요.")
    if asset.customer_id is not None and asset.customer_id != lay.customer_id:
        raise BusinessError(
            f"{asset.code}은(는) 다른 고객의 것이에요.", "같은 고객 것(또는 범용)만 연결해요."
        )
    if asset.kind == "MD":  # 목형은 칼선에 (12/29): 같은 칼선의 판 모두 같은 목형
        from app.domain.masterdata import dielines

        dielines.link_die(db, dielines.ensure(db, lay), asset)
        md_lt = db.scalar(
            select(LayoutTool).where(LayoutTool.layout_id == lay.id, LayoutTool.kind == "MD")
        )
        assert md_lt is not None
        db.refresh(md_lt, ["asset"])
        return md_lt
    if asset.kind != "MT":
        detail_id = None
    elif detail_id is not None:
        detail = db.get(ProcessDetail, detail_id)
        if detail is None or detail.process_code != FOIL_PROCESS:
            raise BusinessError("박·형압판은 후가공 세부 공정 칸에 연결해요.")
    lt = db.scalar(
        select(LayoutTool).where(
            LayoutTool.layout_id == lay.id,
            LayoutTool.kind == asset.kind,
            LayoutTool.process_detail_id.is_(None)
            if detail_id is None
            else LayoutTool.process_detail_id == detail_id,
        )
    )
    before = lt.asset.code if lt is not None else None
    if lt is None:
        lt = LayoutTool(layout_id=lay.id, kind=asset.kind, process_detail_id=detail_id)
        db.add(lt)
    lt.asset_id = asset.id
    db.flush()
    db.refresh(lt, ["asset"])
    audit.record(
        db,
        "link_tool",
        "layout",
        lay.id,
        summary=f"{lay.code} {KIND_LABEL[asset.kind]} "
        + (f"{before} → {asset.code}" if before and before != asset.code else asset.code),
    )
    return lt


def unlink(db: Session, lt: LayoutTool) -> None:
    lay = db.get(Layout, lt.layout_id)
    if lt.kind == "MD" and lay is not None and lay.dieline_id is not None:
        from app.domain.masterdata import dielines

        dielines.link_die(db, dielines.ensure(db, lay), None)  # 칼선의 판 모두에서 풀린다
        return
    audit.record(
        db,
        "unlink_tool",
        "layout",
        lt.layout_id,
        summary=f"{lay.code if lay else ''} {KIND_LABEL[lt.kind]} {lt.asset.code} 연결 해제",
    )
    db.delete(lt)
    db.flush()


def copy_links(db: Session, src: Layout, dst: Layout) -> None:
    """새 버전: 연결을 이어받는다 (목형실이 확정 전에 바꿀 수 있다)."""
    for lt in links(db, src.id):
        db.add(
            LayoutTool(
                layout_id=dst.id,
                kind=lt.kind,
                process_detail_id=lt.process_detail_id,
                asset_id=lt.asset_id,
            )
        )
    db.flush()


def layouts_using(db: Session, asset: Asset) -> list[tuple[Layout, LayoutTool]]:
    rows = db.execute(
        select(Layout, LayoutTool)
        .join(LayoutTool, LayoutTool.layout_id == Layout.id)
        .where(LayoutTool.asset_id == asset.id)
        .order_by(Layout.code)
    ).all()
    return [(lay, lt) for lay, lt in rows]


def layout_ids_using_kind(db: Session, kind: str) -> set[int]:
    """그 구분의 쓸 수 있는 목형·판이 연결된 판배열 (목형 발주 화면)."""
    return set(
        db.scalars(
            select(LayoutTool.layout_id)
            .join(Asset, Asset.id == LayoutTool.asset_id)
            .where(LayoutTool.kind == kind, Asset.status != "disposed")
        )
    )
