"""MES 실적·Split(개체 Lot)·외주 발주·Lot 이동 (설계서 8·15·16·17.4, 개발 계획 M5).

- 공정 실적은 작업지시 하나에 한 번 확정한다 (데모 범위. 분할 실적은 보완 단계).
- Split 전 재공은 Job Lot(= Job)이 시트 수로, Split 뒤는 개체 Lot이 EA로 갖는다.
- 재공이 어디 있는지(사내 / 외주처)는 Lot 이동을 '받는 쪽이 수령 확인'해야 바뀐다 (17.5).
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.activity import ActivityMixin, track_status
from app.core.db import AuditMixin, Base, IdMixin, VersionMixin
from app.domain.masterdata.models import MONEY, QTY, UNIT_PRICE, Asset, Item, PalletType, Partner

if TYPE_CHECKING:
    from app.domain.shipping.models import Shipment

PIECE_STATUSES = ("wip", "stocked", "done")


class PieceLot(IdMixin, AuditMixin, VersionMixin, Base):
    """개체 Lot: Split 실적으로 생긴 품목별 EA 묶음 (8.1). 예: SO-…-J01-S01."""

    __tablename__ = "piece_lot"
    __table_args__ = (CheckConstraint(f"status IN {PIECE_STATUSES}", name="status"),)

    code: Mapped[str] = mapped_column(Text, unique=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("job.id"), index=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"))
    order_line_id: Mapped[int | None] = mapped_column(ForeignKey("sales_order_line.id"))
    up: Mapped[int] = mapped_column()
    expected_qty: Mapped[Decimal] = mapped_column(QTY)  # 완료 시트 × 조
    good_qty: Mapped[Decimal] = mapped_column(QTY)
    defect_qty: Mapped[Decimal] = mapped_column(QTY, default=Decimal(0))
    diff_reason: Mapped[str | None] = mapped_column(Text)
    qty: Mapped[Decimal] = mapped_column(QTY)  # 지금 수량 (다음 공정 양품으로 갱신)
    status: Mapped[str] = mapped_column(Text, default="wip")
    holder_partner_id: Mapped[int | None] = mapped_column(ForeignKey("partner.id"))  # None = 사내

    item: Mapped[Item] = relationship(lazy="joined")
    holder_partner: Mapped[Partner | None] = relationship(lazy="joined")


class WorkResult(IdMixin, AuditMixin, Base):
    """공정 실적 (15.2). 외주 공정 실적은 외주사가 포털에서 넣는다 (partner_id)."""

    __tablename__ = "work_result"
    __table_args__ = (CheckConstraint("press IS NULL OR press IN ('dg','hl')", name="press"),)

    work_order_id: Mapped[int] = mapped_column(ForeignKey("work_order.id"), index=True)
    input_qty: Mapped[Decimal] = mapped_column(QTY)
    good_qty: Mapped[Decimal] = mapped_column(QTY)
    defect_qty: Mapped[Decimal] = mapped_column(QTY, default=Decimal(0))
    defect_reason: Mapped[str | None] = mapped_column(Text)
    photo_file_id: Mapped[int | None] = mapped_column(ForeignKey("file_object.id"))  # 불량 사진
    worker_user_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))
    equipment_id: Mapped[int | None] = mapped_column(ForeignKey("equipment.id"))
    partner_id: Mapped[int | None] = mapped_column(ForeignKey("partner.id"))
    is_proxy: Mapped[bool] = mapped_column(Boolean, default=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(Text)
    # 출력한 판형 (12/31): 나중에 작업지시의 판형이 바뀌어도 사용 개수는 그대로
    press: Mapped[str | None] = mapped_column(Text)
    # 실적을 넣을 때의 사내 단가 (pricing.dump). 비면(단가 없음·외주) 원가를 볼 때 찾는다
    price_terms: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class LotUsage(IdMixin, Base):
    """실적이 쓴 Lot (자재·구성품 차감, Lot 추적 9.2). 완제품 Lot ← 본체·구성품 Lot."""

    __tablename__ = "lot_usage"

    result_id: Mapped[int] = mapped_column(ForeignKey("work_result.id"), index=True)
    stock_lot_id: Mapped[int | None] = mapped_column(ForeignKey("stock_lot.id"))
    piece_lot_id: Mapped[int | None] = mapped_column(ForeignKey("piece_lot.id"))
    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"))
    qty: Mapped[Decimal] = mapped_column(QTY)
    kind: Mapped[str] = mapped_column(Text)  # consume(차감) / output(생산 Lot)

    item: Mapped[Item] = relationship(lazy="joined")


OS_STATUSES = ("draft", "sent", "accepted", "adjust", "rejected", "done", "cancelled")


class OutsourceOrder(IdMixin, AuditMixin, VersionMixin, ActivityMixin, Base):
    """외주 발주: 라우팅 외주 줄(작업지시)마다 하나 (15.1, 16.2). Split 전은 매, 후는 EA.
    업체를 바꾸면 (12/18, 영업 승인) 앞 발주는 취소하고 새로 낸다: 취소 아닌 발주가 하나."""

    __tablename__ = "outsource_order"
    __table_args__ = (
        CheckConstraint(f"status IN {OS_STATUSES}", name="status"),
        Index(
            "uq_outsource_order_active_wo",
            "work_order_id",
            unique=True,
            postgresql_where=text("status <> 'cancelled'"),
        ),
    )

    code: Mapped[str] = mapped_column(Text, unique=True)  # OS-날짜-일련 (미결 28)
    partner_id: Mapped[int] = mapped_column(ForeignKey("partner.id"), index=True)
    work_order_id: Mapped[int] = mapped_column(ForeignKey("work_order.id"), index=True)
    qty: Mapped[Decimal] = mapped_column(QTY)
    unit_code: Mapped[str] = mapped_column(ForeignKey("unit.code"))
    unit_price: Mapped[Decimal] = mapped_column(UNIT_PRICE, default=Decimal(0))
    amount: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))  # 최소 정산 적용
    # 단가 출처 (12/17): partner 외주처 / general 사내 공정 단가 / none 단가 입력 필요 / manual 직접
    price_source: Mapped[str | None] = mapped_column(Text)
    # 발주할 때의 단가표 줄 (12/31, pricing.dump). 수량이 바뀌어도 이 단가로 계산한다.
    # 직접 입력·단가 입력 필요면 비운다
    price_terms: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    required_date: Mapped[date | None] = mapped_column(Date)  # 요청 완료일 (포털 노출)
    status: Mapped[str] = mapped_column(Text, default="draft")
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    viewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    start_plan: Mapped[date | None] = mapped_column(Date)  # 외주사 회신 작업 일정
    finish_plan: Mapped[date | None] = mapped_column(Date)
    reply_reason: Mapped[str | None] = mapped_column(Text)
    note: Mapped[str | None] = mapped_column(Text)

    partner: Mapped[Partner] = relationship(lazy="joined")


MOVE_STATUSES = ("shipped", "received", "diff", "cancelled")


class LotMove(IdMixin, AuditMixin, Base):
    """사급 출고·외주 출고 (16.1). 받는 쪽이 수령 확인해야 재공 위치가 바뀐다 (17.5).

    from/to partner가 비면 사내. to_kind: inhouse(사내 반입) / partner(외주처) / customer(직납).
    """

    __tablename__ = "lot_move"
    __table_args__ = (
        CheckConstraint(f"status IN {MOVE_STATUSES}", name="status"),
        CheckConstraint("to_kind IN ('inhouse','partner','customer')", name="to_kind"),
    )

    job_id: Mapped[int] = mapped_column(ForeignKey("job.id"), index=True)
    piece_lot_id: Mapped[int | None] = mapped_column(ForeignKey("piece_lot.id"))
    outsource_order_id: Mapped[int | None] = mapped_column(ForeignKey("outsource_order.id"))
    from_partner_id: Mapped[int | None] = mapped_column(ForeignKey("partner.id"))
    to_kind: Mapped[str] = mapped_column(Text)
    to_partner_id: Mapped[int | None] = mapped_column(ForeignKey("partner.id"), index=True)
    qty: Mapped[Decimal] = mapped_column(QTY)
    unit_code: Mapped[str] = mapped_column(ForeignKey("unit.code"))
    shipped_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(Text, default="shipped")
    received_qty: Mapped[Decimal | None] = mapped_column(QTY)
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_by: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))
    diff_reason: Mapped[str | None] = mapped_column(Text)
    photo_file_id: Mapped[int | None] = mapped_column(ForeignKey("file_object.id"))  # 차이 사진
    is_proxy: Mapped[bool] = mapped_column(Boolean, default=False)
    note: Mapped[str | None] = mapped_column(Text)

    from_partner: Mapped[Partner | None] = relationship(
        foreign_keys=[from_partner_id], lazy="joined"
    )
    to_partner: Mapped[Partner | None] = relationship(foreign_keys=[to_partner_id], lazy="joined")


ASSET_MOVE_STATUSES = ("shipped", "received", "cancelled")


class AssetMove(IdMixin, AuditMixin, Base):
    """금형·판 사급 출고·반납 (12/17, 설계서 16장 사급 대상 '자산'). 받는 쪽이 수령 확인해야
    자산의 지금 있는 곳(holder_partner_id)이 바뀐다. from/to partner가 비면 사내."""

    __tablename__ = "asset_move"
    __table_args__ = (CheckConstraint(f"status IN {ASSET_MOVE_STATUSES}", name="status"),)

    asset_id: Mapped[int] = mapped_column(ForeignKey("asset.id"), index=True)
    outsource_order_id: Mapped[int | None] = mapped_column(
        ForeignKey("outsource_order.id"), index=True
    )
    from_partner_id: Mapped[int | None] = mapped_column(ForeignKey("partner.id"))
    to_partner_id: Mapped[int | None] = mapped_column(ForeignKey("partner.id"), index=True)
    shipped_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(Text, default="shipped")
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_by: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))
    is_proxy: Mapped[bool] = mapped_column(Boolean, default=False)
    note: Mapped[str | None] = mapped_column(Text)

    asset: Mapped[Asset] = relationship(lazy="joined")
    from_partner: Mapped[Partner | None] = relationship(
        foreign_keys=[from_partner_id], lazy="joined"
    )
    to_partner: Mapped[Partner | None] = relationship(foreign_keys=[to_partner_id], lazy="joined")


PALLET_MOVE_KINDS = ("in", "out", "use", "adjust")


class PalletMove(IdMixin, AuditMixin, Base):
    """파렛트 입출고 (12/23). 재고 = 입고 − 출고 − 포장 사용 ± 조정.

    in(입고: 구매·렌탈·회수) / out(출고: 용도 = 고객 납품용·외주 공정용·반납·기타) /
    use(포장 사용: 마지막 공정 포장 정보에서 저절로) / adjust(조정: 실사 차이, 음수 가능)."""

    __tablename__ = "pallet_move"
    __table_args__ = (
        CheckConstraint(f"kind IN {PALLET_MOVE_KINDS}", name="kind"),
        CheckConstraint("kind = 'adjust' OR qty > 0", name="qty"),
        CheckConstraint(
            "purpose IS NULL OR purpose IN ('customer','outsource','return','etc')",
            name="purpose",
        ),
    )

    pallet_type_id: Mapped[int] = mapped_column(ForeignKey("pallet_type.id"), index=True)
    moved_on: Mapped[date] = mapped_column(Date)
    kind: Mapped[str] = mapped_column(Text)
    qty: Mapped[int] = mapped_column()
    partner_id: Mapped[int | None] = mapped_column(ForeignKey("partner.id"))  # 어디서·어디로
    # 출고 용도 (12/23): 고객 납품용·외주 공정용(싸바리 등 외주처가 포장)·반납·기타
    purpose: Mapped[str | None] = mapped_column(Text)
    work_order_id: Mapped[int | None] = mapped_column(ForeignKey("work_order.id"), index=True)
    # 회수 입고 (12/23): 어느 출하로 나간 파렛트를 돌려받았는지
    shipment_id: Mapped[int | None] = mapped_column(ForeignKey("shipment.id"), index=True)
    note: Mapped[str | None] = mapped_column(Text)

    pallet_type: Mapped[PalletType] = relationship(lazy="joined")
    partner: Mapped[Partner | None] = relationship(lazy="joined")
    shipment: Mapped[Shipment | None] = relationship(lazy="select")


class PackPallet(IdMixin, AuditMixin, Base):
    """포장 파렛트 하나 (12/23): 박스 입수·박스 수·낱개, 쓴 파렛트, 포장된 장·폭·고.
    마지막 공정(접착·조립) 실적 또는 탈지(Split) 뒤 품목별로 넣는다. 번호 = 개체 Lot 번호 + -P01…"""

    __tablename__ = "pack_pallet"

    code: Mapped[str] = mapped_column(Text, unique=True)
    work_order_id: Mapped[int] = mapped_column(ForeignKey("work_order.id"), index=True)
    result_id: Mapped[int] = mapped_column(ForeignKey("work_result.id"), index=True)
    piece_lot_id: Mapped[int | None] = mapped_column(ForeignKey("piece_lot.id"), index=True)
    seq: Mapped[int] = mapped_column()
    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"))
    pallet_type_id: Mapped[int] = mapped_column(ForeignKey("pallet_type.id"))
    box_qty: Mapped[int] = mapped_column()  # 한 박스에 몇 개 (EA)
    boxes: Mapped[int] = mapped_column()  # 파렛트당 박스 수
    loose: Mapped[int] = mapped_column(default=0)  # 박스에 못 채운 낱개 (EA)
    qty: Mapped[Decimal] = mapped_column(QTY)  # 박스 수 × 입수 + 낱개
    length: Mapped[int] = mapped_column()  # 포장된 장 (mm)
    width: Mapped[int] = mapped_column()  # 포장된 폭 (mm)
    height: Mapped[int] = mapped_column()  # 포장된 고 (mm, 파렛트 포함)

    pallet_type: Mapped[PalletType] = relationship(lazy="joined")
    item: Mapped[Item] = relationship(lazy="joined")

    @property
    def size_text(self) -> str:
        return f"{self.length:,}×{self.width:,}×{self.height:,}"


# 상태가 바뀌면 진행 기록에 저절로 한 줄 (12/15)
from app.domain.mes import rules as _rules  # noqa: E402

track_status("outsource_order", _rules.OS_STATUS)
