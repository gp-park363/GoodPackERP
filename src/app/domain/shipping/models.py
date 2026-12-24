"""출하 (설계서 18장, 개발 계획 M6): 출하 지시 → 완제품 Lot 할당 → 출하 확정(= 매출)·거래명세서.

- 출하 지시는 수주 라인 단위로 낸다. 한 출하에 같은 수주의 여러 라인을 담을 수 있다.
- 출하 확정 때 할당한 Lot 수량을 차감하고 거래명세서를 발행한다. 매출은 출하일 기준.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import BigInteger, CheckConstraint, Date, DateTime, ForeignKey, Integer, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.activity import ActivityMixin, track_status
from app.core.db import AuditMixin, Base, IdMixin, VersionMixin
from app.domain.masterdata.models import MONEY, QTY, UNIT_PRICE, Customer, Item, Partner
from app.domain.material.models import StockLot

SHIPMENT_STATUSES = ("draft", "confirmed", "cancelled")
# 거래명세표 추가 항목: 이름 기본값과 개발비 세부 항목 제안 (직접 적어도 된다, 12/14)
CHARGE_NAMES = ("개발비", "변경 비용", "운송비", "기타")
CHARGE_DETAILS = ("디자인비", "목형비", "금형비", "판비", "샘플비")


class Shipment(IdMixin, AuditMixin, VersionMixin, ActivityMixin, Base):
    """출하 (SH-날짜-일련, 미결 28). 확정 = 매출 확정, 거래명세서 발행."""

    __tablename__ = "shipment"
    __table_args__ = (CheckConstraint(f"status IN {SHIPMENT_STATUSES}", name="status"),)

    code: Mapped[str] = mapped_column(Text, unique=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("sales_order.id"), index=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customer.id"), index=True)
    ship_date: Mapped[date] = mapped_column(Date, index=True)
    status: Mapped[str] = mapped_column(Text, default="draft")
    ship_to: Mapped[str | None] = mapped_column(Text)
    vehicle: Mapped[str | None] = mapped_column(Text)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirmed_by: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))
    note: Mapped[str | None] = mapped_column(Text)
    # 외주처 → 고객 직납 (16.1 ③, 18장): 외주사가 포털에서 인수 증빙을 올리면 확정
    direct_partner_id: Mapped[int | None] = mapped_column(ForeignKey("partner.id"), index=True)
    receiver_name: Mapped[str | None] = mapped_column(Text)  # 인수자 (서명 대신 성명)
    proof_file_id: Mapped[int | None] = mapped_column(ForeignKey("file_object.id"))  # 인수 사진

    customer: Mapped[Customer] = relationship(lazy="joined")
    direct_partner: Mapped[Partner | None] = relationship(lazy="joined")
    lines: Mapped[list[ShipmentLine]] = relationship(
        lazy="selectin", cascade="all, delete-orphan", order_by="ShipmentLine.seq"
    )
    charges: Mapped[list[ShipmentCharge]] = relationship(
        lazy="selectin", cascade="all, delete-orphan", order_by="ShipmentCharge.seq"
    )

    @property
    def supply(self) -> Decimal:
        """공급가액 = 품목 줄 금액 + 품목 없는 줄(개발비·고객 청구) 금액."""
        return sum((sl.amount for sl in self.lines), Decimal(0)) + sum(
            (c.amount for c in self.charges), Decimal(0)
        )

    @property
    def free_amount(self) -> Decimal:
        """무상 공급액 합계 (별도 표시, 공급가액·부가세에 넣지 않는다, 12/14)."""
        return sum((sl.free_amount for sl in self.lines), Decimal(0))


class ShipmentLine(IdMixin, AuditMixin, Base):
    """출하 라인 = 수주 라인 × 수량. 금액 = 납품수량 × 수주 단가.

    qty = 납품수량 (청구), free_qty = 무상 (변경 검토 3.8). 재고는 둘을 더해 뺀다."""

    __tablename__ = "shipment_line"

    shipment_id: Mapped[int] = mapped_column(ForeignKey("shipment.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer, default=10)
    order_line_id: Mapped[int] = mapped_column(ForeignKey("sales_order_line.id"), index=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"))
    qty: Mapped[Decimal] = mapped_column(QTY)
    free_qty: Mapped[Decimal] = mapped_column(QTY, default=Decimal(0), server_default="0")
    unit_price: Mapped[Decimal] = mapped_column(UNIT_PRICE, default=Decimal(0))
    amount: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    cost_amount: Mapped[Decimal | None] = mapped_column(MONEY)  # 매출 원가 (Lot 단가 × 수량)

    item: Mapped[Item] = relationship(lazy="joined")
    picks: Mapped[list[ShipmentPick]] = relationship(lazy="selectin", cascade="all, delete-orphan")

    @property
    def total_qty(self) -> Decimal:
        return self.qty + self.free_qty

    @property
    def free_amount(self) -> Decimal:
        """무상 공급액 = 무상 수량 × 단가. 청구하지 않고 부가세도 없다 (12/14)."""
        return (self.free_qty * self.unit_price).quantize(Decimal(1))


class ShipmentCharge(IdMixin, AuditMixin, Base):
    """거래명세표의 품목 없는 줄 (변경 검토 3.8): 개발비, 3.6 고객 청구 비용. 영업이 추가한다.
    개발비는 세부 항목(디자인비·목형비·금형비 등)을 적는다 (12/14).
    change_cost_id가 있으면 그 변경 비용을 청구한 줄 (한 번만).
    design_id가 있으면 그 디자인 작업의 디자인비(별도 청구)를 청구한 줄 (한 번만, 12/16)."""

    __tablename__ = "shipment_charge"
    __table_args__ = (
        CheckConstraint(
            "prep_kind IS NULL OR prep_kind IN ('design','die','plate')", name="prep_kind"
        ),
    )

    shipment_id: Mapped[int] = mapped_column(ForeignKey("shipment.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer, default=10)
    description: Mapped[str] = mapped_column(Text)
    detail: Mapped[str | None] = mapped_column(Text)  # 세부 항목: 디자인비·목형비·금형비 등
    amount: Mapped[Decimal] = mapped_column(MONEY)
    change_cost_id: Mapped[int | None] = mapped_column(
        ForeignKey("change_cost.id"), unique=True, index=True
    )
    design_id: Mapped[int | None] = mapped_column(ForeignKey("design.id"), unique=True, index=True)
    # 준비비 (12/24): 그 수주 줄의 준비비(design/die/plate)를 청구한 줄. 취소한 출하 밖에서 한 번만
    order_line_id: Mapped[int | None] = mapped_column(ForeignKey("sales_order_line.id"), index=True)
    prep_kind: Mapped[str | None] = mapped_column(Text)


class ShipmentPick(IdMixin, Base):
    """출하 라인에 할당한 완제품 Lot (스캔 적재). 확정 때 Lot 수량을 차감한다."""

    __tablename__ = "shipment_pick"

    line_id: Mapped[int] = mapped_column(ForeignKey("shipment_line.id"), index=True)
    stock_lot_id: Mapped[int] = mapped_column(ForeignKey("stock_lot.id"))
    qty: Mapped[Decimal] = mapped_column(QTY)
    loaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # 스캔 적재

    lot: Mapped[StockLot] = relationship(lazy="joined")


# 상태가 바뀌면 진행 기록에 저절로 한 줄 (12/15)
track_status("shipment", {"draft": "출하 지시", "confirmed": "출하 확정", "cancelled": "취소"})
