"""금형·판 사급 (12/17, 설계서 16장 사급 대상 '자산'): 외주 공정에 목형·박·형압판·수지판을
보내고 받는다.

- 사급 출고: 외주 발주 화면에서 그 공정에 쓰는 금형·판을 외주처로 보낸다 (사내 → 외주처,
  다른 외주처에 있으면 그 외주처 → 이 외주처 대리 입력).
- 받는 쪽이 수령 확인해야 자산의 지금 있는 곳(Asset.holder_partner_id)이 바뀐다.
  외주처는 포털에서, 전화로 받았으면 우리 담당자가 대리 입력.
- 반납: 외주처가 포털에서 사내로 보내고(또는 대리 입력), 사내에서 수령 확인한다.
- 박·수지판을 외주처로 바로 납품받으면 입고 때부터 그 외주처에 있다 (production.tooling).
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit, clock, notify
from app.core.auth.service import users_with_permission
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata.models import Asset, LayoutTool, Partner
from app.domain.mes import service as mes
from app.domain.mes.models import AssetMove, OutsourceOrder
from app.domain.production.models import Job

RECEIVE_PERM = "outsource.edit"  # 반납 사내 수령 확인·알림 (외주 담당)


def where(db: Session, asset: Asset) -> str:
    if asset.holder_partner_id is None:
        return "사내"
    p = db.get(Partner, asset.holder_partner_id)
    return p.name if p else "외주처"


def open_move(db: Session, asset: Asset) -> AssetMove | None:
    return db.scalar(
        select(AssetMove)
        .where(AssetMove.asset_id == asset.id, AssetMove.status == "shipped")
        .limit(1)
    )


def history(db: Session, asset: Asset) -> list[AssetMove]:
    return list(
        db.scalars(
            select(AssetMove).where(AssetMove.asset_id == asset.id).order_by(AssetMove.id.desc())
        )
    )


def os_assets(db: Session, os: OutsourceOrder) -> list[tuple[Asset, AssetMove | None]]:
    """외주 발주 공정에 쓰는 금형·판과 이동 중인 출고."""
    wo = mes.os_wo(db, os)
    job = mes.job_of(db, wo)
    return [(a, open_move(db, a)) for a in mes.assets_for(db, job, wo)]


def resin_by_partner(job: Job) -> bool:
    """수지판을 외주사가 직접 조달 (품목 '수지판 조달', 원단 외주 인쇄). 사급하지 않는다."""
    return any(ji.item.resin_plate_supply == "partner" for ji in job.items)


def ship(
    db: Session,
    asset: Asset,
    actor: mes.Actor,
    *,
    to_partner_id: int | None,
    os: OutsourceOrder | None = None,
    note: str | None = None,
) -> AssetMove:
    """금형·판 보내기. to_partner_id가 비면 사내 반납. 포털은 자기에게 있는 것만 보낸다."""
    src = asset.holder_partner_id
    if actor.partner_id is not None and actor.partner_id != src:
        raise NotFoundError("금형·판을 찾을 수 없어요.")
    if asset.status == "disposed":
        raise BusinessError("폐기한 금형·판이에요.")
    if src == to_partner_id:
        raise BusinessError(f"이미 {where(db, asset)}에 있어요.")
    if open_move(db, asset) is not None:
        raise BusinessError("이미 보낸 것이 수령 확인을 기다리고 있어요.")
    if os is not None and os.status not in ("sent", "accepted", "adjust"):
        raise BusinessError("보낸 외주 발주로만 사급 출고해요.")
    mv = AssetMove(
        asset_id=asset.id,
        outsource_order_id=os.id if os else None,
        from_partner_id=src,
        to_partner_id=to_partner_id,
        shipped_at=clock.now(),
        status="shipped",
        is_proxy=actor.is_proxy,
        note=note,
    )
    db.add(mv)
    db.flush()
    title = f"{asset.code} {asset.name}"
    if to_partner_id is not None:
        notify.notify(
            db,
            "move.incoming",
            f"금형·판 수령 확인 요청 {asset.code}",
            body=f"{title} 출고됨",
            link=f"/os/{os.id}" if os else "/",
            entity="asset_move",
            entity_id=mv.id,
            partner_ids=[to_partner_id],
        )
    else:
        ids = users_with_permission(db, RECEIVE_PERM)
        if ids:
            notify.notify(
                db,
                "move.incoming",
                f"금형·판 반납 예정 {asset.code}",
                body=f"{title} ← {where(db, asset)}",
                link=f"{register_url(asset)}/{asset.id}",
                entity="asset_move",
                entity_id=mv.id,
                user_ids=ids,
            )
    dest = db.get(Partner, to_partner_id) if to_partner_id else None
    to = dest.name if dest else "사내"
    audit.record(
        db,
        "ship",
        "asset",
        asset.id,
        summary=f"{asset.code} {where(db, asset)} → {to}" + (" (대리)" if actor.is_proxy else ""),
    )
    return mv


def receive(db: Session, mv: AssetMove, actor: mes.Actor) -> AssetMove:
    """받는 쪽 수령 확인 → 자산이 있는 곳 이동. 외주처 = 포털 또는 대리, 사내 = 우리 담당자."""
    if mv.status != "shipped":
        raise BusinessError("수령 확인할 출고가 아니에요.")
    if mv.to_partner_id is not None:
        if actor.partner_id is not None and actor.partner_id != mv.to_partner_id:
            raise NotFoundError("출고를 찾을 수 없어요.")
        if actor.partner_id is None and not actor.is_proxy:
            raise BusinessError("외주처 수령 확인은 외주사가 포털에서 해요 (또는 대리 입력).")
    elif actor.partner_id is not None:
        raise NotFoundError("출고를 찾을 수 없어요.")
    asset = db.get(Asset, mv.asset_id)
    assert asset is not None
    mv.status, mv.received_at, mv.received_by = "received", clock.now(), actor.user_id
    asset.holder_partner_id = mv.to_partner_id
    audit.record(
        db,
        "receive",
        "asset",
        asset.id,
        summary=f"{asset.code} {where(db, asset)} 수령" + (" (대리)" if actor.is_proxy else ""),
    )
    return mv


def cancel(db: Session, mv: AssetMove) -> None:
    """잘못 보낸 출고 취소 (받기 전만). 자산은 보낸 곳에 그대로."""
    if mv.status != "shipped":
        raise BusinessError("수령 확인 전 출고만 취소해요.")
    mv.status = "cancelled"
    audit.record(db, "cancel", "asset", mv.asset_id, summary="금형·판 출고 취소")


def incoming(db: Session, partner_id: int | None) -> list[AssetMove]:
    """수령 확인할 금형·판 (외주처, 또는 None = 사내 반납)."""
    cond = (
        AssetMove.to_partner_id == partner_id
        if partner_id is not None
        else AssetMove.to_partner_id.is_(None)
    )
    return list(
        db.scalars(
            select(AssetMove).where(cond, AssetMove.status == "shipped").order_by(AssetMove.id)
        ).unique()
    )


def held(db: Session, partner_id: int, job: Job | None = None) -> list[Asset]:
    """그 외주처에 있는 금형·판 (반납할 것). job을 주면 그 Job 합판 구성·품목 것만."""
    stmt = select(Asset).where(Asset.holder_partner_id == partner_id, Asset.status != "disposed")
    if job is not None:  # 그 Job 판배열에 연결된 것
        ids = select(LayoutTool.asset_id).where(LayoutTool.layout_id == job.layout_id)
        stmt = stmt.where(Asset.id.in_(ids))
    return list(db.scalars(stmt.order_by(Asset.code)))


def get_move(db: Session, move_id: int) -> AssetMove:
    mv = db.get(AssetMove, move_id)
    if mv is None:
        raise NotFoundError("출고를 찾을 수 없어요.")
    return mv


def register_url(asset: Asset) -> str:
    return "/masterdata/assets" if asset.kind == "MD" else "/masterdata/plate-assets"
