"""자재 소요(MRP)·발주·입고 확약·재고 Lot (설계서 14장, 17.3, 개발 계획 M3).

발주 라인 상태 (14.3):
    ordered(발주) → received(수신) → awaiting(회신 대기 = 수신 후 미회신) → confirmed(확약)
    → shipped(출하 통지) → partial(부분 입고) → done(입고 완료)
    조정 요청(adjust)·거절(rejected)은 구매 담당이 확인한다 (17.5).
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.activity import ActivityMixin, track_status
from app.core.db import AuditMixin, Base, IdMixin, VersionMixin
from app.domain.masterdata.models import MONEY, QTY, UNIT_PRICE, Item, Location, Partner
from app.domain.masterdata.sheet_size import SIZE_PAIR, SheetSizeMixin

PO_STATUSES = ("draft", "sent", "closed", "cancelled")
LINE_STATUSES = (
    "draft",
    "ordered",
    "received",
    "confirmed",
    "adjust",
    "rejected",
    "shipped",
    "partial",
    "done",
    "cancelled",
)


class PurchaseOrder(IdMixin, AuditMixin, VersionMixin, ActivityMixin, Base):
    __tablename__ = "purchase_order"
    __table_args__ = (CheckConstraint(f"status IN {PO_STATUSES}", name="status"),)

    code: Mapped[str] = mapped_column(Text, unique=True)  # PO-날짜-일련 (미결 28)
    partner_id: Mapped[int] = mapped_column(ForeignKey("partner.id"), index=True)
    status: Mapped[str] = mapped_column(Text, default="draft")
    order_date: Mapped[date | None] = mapped_column(Date)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reply_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # 미결 14
    viewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # 포털 열람 = 수신
    ship_to: Mapped[str | None] = mapped_column(Text)  # 입고지 (사내 창고 / 외주처 직납)
    # 외주처 직납 (14.3·14.5): 그 외주처가 포털에서 수령 확인하면 외주처 보관 재고로 입고
    deliver_partner_id: Mapped[int | None] = mapped_column(ForeignKey("partner.id"), index=True)
    note: Mapped[str | None] = mapped_column(Text)

    partner: Mapped[Partner] = relationship(lazy="joined", foreign_keys=[partner_id])
    deliver_partner: Mapped[Partner | None] = relationship(
        lazy="joined", foreign_keys=[deliver_partner_id]
    )
    lines: Mapped[list[PurchaseOrderLine]] = relationship(
        cascade="all, delete-orphan", order_by="PurchaseOrderLine.seq", lazy="selectin"
    )


class PurchaseOrderLine(IdMixin, AuditMixin, SheetSizeMixin, Base):
    __tablename__ = "purchase_order_line"
    __table_args__ = (
        UniqueConstraint("po_id", "seq"),
        CheckConstraint(f"status IN {LINE_STATUSES}", name="status"),
        CheckConstraint(SIZE_PAIR, name="sheet_size"),
    )

    po_id: Mapped[int] = mapped_column(ForeignKey("purchase_order.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"), index=True)
    job_id: Mapped[int | None] = mapped_column(ForeignKey("job.id"), index=True)
    # 원지·원단 선발주 (v1.4 3.10): 가발주에 연결, Job은 고객 발주 확정 때 맞춰 보고 채운다
    preorder_order_id: Mapped[int | None] = mapped_column(ForeignKey("sales_order.id"), index=True)
    # 구매해서 파는 완제품: 영업이 발주한 고객 발주 라인 (변경 검토 3.2). 입고 = 출하 가능 재고
    order_line_id: Mapped[int | None] = mapped_column(ForeignKey("sales_order_line.id"), index=True)
    qty: Mapped[Decimal] = mapped_column(QTY)
    unit_code: Mapped[str] = mapped_column(ForeignKey("unit.code"))
    unit_price: Mapped[Decimal] = mapped_column(UNIT_PRICE, default=Decimal(0))
    required_date: Mapped[date | None] = mapped_column(Date)  # 요청 입고일
    status: Mapped[str] = mapped_column(Text, default="draft")
    # 조정 요청 내용 (구매 담당 확인 전)
    adjust_qty: Mapped[Decimal | None] = mapped_column(QTY)
    adjust_date: Mapped[date | None] = mapped_column(Date)
    adjust_reason: Mapped[str | None] = mapped_column(Text)
    note: Mapped[str | None] = mapped_column(Text)

    item: Mapped[Item] = relationship(lazy="joined")
    deliveries: Mapped[list[Delivery]] = relationship(
        cascade="all, delete-orphan", order_by="Delivery.seq", lazy="selectin"
    )
    replies: Mapped[list[PoReply]] = relationship(
        cascade="all, delete-orphan", order_by="PoReply.id", lazy="selectin"
    )


class Delivery(IdMixin, AuditMixin, Base):
    """납품 일정 (분할 납품: 발주 라인 하나에 여러 줄, 14.3)."""

    __tablename__ = "po_delivery"
    __table_args__ = (
        UniqueConstraint("line_id", "seq"),
        CheckConstraint(
            "status IN ('requested','confirmed','shipped','received','returned','cancelled')",
            name="status",
        ),
        CheckConstraint(
            "diff_action IS NULL OR diff_action IN ('open','closed','more','returned')",
            name="diff_action",
        ),
    )

    line_id: Mapped[int] = mapped_column(ForeignKey("purchase_order_line.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    qty: Mapped[Decimal] = mapped_column(QTY)
    confirmed_date: Mapped[date] = mapped_column(Date)  # 확약 입고일 (현재)
    first_confirmed_date: Mapped[date] = mapped_column(Date)  # 최초 확약일 (평균 지연일, 14.6)
    status: Mapped[str] = mapped_column(Text, default="confirmed")
    # 출하 통지 (17.3)
    shipped_on: Mapped[date | None] = mapped_column(Date)
    ship_qty: Mapped[Decimal | None] = mapped_column(QTY)
    vehicle: Mapped[str | None] = mapped_column(Text)
    supplier_lot: Mapped[str | None] = mapped_column(Text)
    # 입고
    received_qty: Mapped[Decimal | None] = mapped_column(QTY)
    received_on: Mapped[date | None] = mapped_column(Date)
    diff_reason: Mapped[str | None] = mapped_column(Text)  # 출하 통지 수량과 다르게 받았을 때
    # 입고 검사 (구매 구성품): 불합격 수량은 Lot에 넣지 않고 공급사 반품·재납품 대상
    reject_qty: Mapped[Decimal | None] = mapped_column(QTY)
    reject_reason: Mapped[str | None] = mapped_column(Text)
    # 입고 수량 차이 처리 (12/22): open(처리 필요) → closed(종료)·more(추가 요청)·returned(반려)
    diff_action: Mapped[str | None] = mapped_column(Text)
    diff_note: Mapped[str | None] = mapped_column(Text)
    request_of_id: Mapped[int | None] = mapped_column(ForeignKey("po_delivery.id"))  # 요청 원인


class PoReply(IdMixin, Base):
    """회신·확약 이력 (14.3): 일시, 회신자, 수단, 확약 입고일, 변경 사유. 고치지 않고 쌓기만."""

    __tablename__ = "po_reply"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('accept','adjust','reject','change','ship','approve_adjust',"
            "'close','more','return','confirm_more')",
            name="kind",
        ),
        CheckConstraint("method IN ('portal','phone','mail','messenger')", name="method"),
    )

    line_id: Mapped[int] = mapped_column(ForeignKey("purchase_order_line.id"), index=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    user_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))
    method: Mapped[str] = mapped_column(Text, default="portal")
    is_proxy: Mapped[bool] = mapped_column(Boolean, default=False)  # 대리 입력 (17.1)
    kind: Mapped[str] = mapped_column(Text)
    summary: Mapped[str] = mapped_column(Text)  # 예: "600매 12/02, 400매 12/04"
    reason: Mapped[str | None] = mapped_column(Text)


class StockLot(IdMixin, AuditMixin, SheetSizeMixin, Base):
    """자재·완제품 Lot 재고 (입고·Split·포장 때 생성, 14.5). 차감은 MES 실적·출하 확정.
    원지·원단은 품목 + 장 + 폭이 같아야 같은 재고다 (12/20)."""

    __tablename__ = "stock_lot"
    __table_args__ = (CheckConstraint(SIZE_PAIR, name="sheet_size"),)

    lot_no: Mapped[str] = mapped_column(Text, unique=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"), index=True)
    location_id: Mapped[int | None] = mapped_column(ForeignKey("location.id"))
    qty: Mapped[Decimal] = mapped_column(QTY)  # 현재 수량 (기준 단위)
    received_on: Mapped[date | None] = mapped_column(Date)
    delivery_id: Mapped[int | None] = mapped_column(ForeignKey("po_delivery.id"))
    supplier_lot: Mapped[str | None] = mapped_column(Text)
    maker: Mapped[str | None] = mapped_column(Text)  # 제조사 (기록만, 재고는 나누지 않는다, 12/20)
    # 고객 전용 재고 (v1.4 3.10): 선발주로 들어온 원지·원단. 그 고객 발주가 먼저 쓴다
    customer_id: Mapped[int | None] = mapped_column(ForeignKey("customer.id"), index=True)
    # 기준 단위당 단가: 입고 = 발주 단가, 완제품·구성품 = 원가 확정 때 (M6). 비면 계산값
    unit_cost: Mapped[Decimal | None] = mapped_column(UNIT_PRICE)
    # 외주처에 있는 완제품 (싸바리 외주 입고 Split 등). 비면 사내. 직납은 그 외주처만 출하한다
    holder_partner_id: Mapped[int | None] = mapped_column(ForeignKey("partner.id"), index=True)

    item: Mapped[Item] = relationship(lazy="joined")
    location: Mapped[Location | None] = relationship(lazy="joined")
    holder_partner: Mapped[Partner | None] = relationship(lazy="joined")


class StockMove(IdMixin, AuditMixin, Base):
    """재고 이동 이력: Lot을 다른 위치로 옮김 (예: 공정 완료 재고 → 완제품 창고, 출하팀).
    Lot 단위로 옮긴다. 누가 언제는 created_by·created_at."""

    __tablename__ = "stock_move"

    lot_id: Mapped[int] = mapped_column(ForeignKey("stock_lot.id"), index=True)
    from_location_id: Mapped[int | None] = mapped_column(ForeignKey("location.id"))
    to_location_id: Mapped[int] = mapped_column(ForeignKey("location.id"))
    qty: Mapped[Decimal] = mapped_column(QTY)
    note: Mapped[str | None] = mapped_column(Text)

    lot: Mapped[StockLot] = relationship(lazy="joined")
    from_location: Mapped[Location | None] = relationship(
        lazy="joined", foreign_keys=[from_location_id]
    )
    to_location: Mapped[Location] = relationship(lazy="joined", foreign_keys=[to_location_id])


class Requirement(IdMixin, AuditMixin, SheetSizeMixin, Base):
    """MRP 소요량 (14.1): Job별 자재 구분마다 총소요 → 가용 재고 차감 → 순소요 → 발주."""

    __tablename__ = "mrp_requirement"
    __table_args__ = (
        CheckConstraint("kind IN ('sheet','plate','general','component','accessory')", name="kind"),
        CheckConstraint(
            "action IN ('purchase','stock','refill','same_sheet','make','none')", name="action"
        ),
        CheckConstraint(
            "leftover_option IS NULL OR leftover_option IN ('stock','loss')", name="leftover_option"
        ),
        CheckConstraint(SIZE_PAIR, name="sheet_size"),
    )

    job_id: Mapped[int | None] = mapped_column(ForeignKey("job.id"), index=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("sales_order.id"), index=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"))
    kind: Mapped[str] = mapped_column(Text)
    gross_qty: Mapped[Decimal] = mapped_column(QTY)
    allocated_qty: Mapped[Decimal] = mapped_column(QTY, default=Decimal(0))  # 가용 재고 충당
    net_qty: Mapped[Decimal] = mapped_column(QTY)
    unit_code: Mapped[str] = mapped_column(ForeignKey("unit.code"))
    need_date: Mapped[date | None] = mapped_column(Date)
    action: Mapped[str] = mapped_column(
        Text
    )  # 발주 / 재고 충당 / 안전재고 보충 / 같은 판 / 별도 Job
    po_line_id: Mapped[int | None] = mapped_column(ForeignKey("purchase_order_line.id"))
    note: Mapped[str | None] = mapped_column(Text)
    # 선발주 (v1.4 3.10): 고객 발주 확정 때 Job 시트와 맞춰 본다 (matched_at). 남는 수량은
    # 고객 재고(stock) 또는 손실(loss, 입고되면 그 수량을 빼고 그달 손실 금액으로)
    preorder: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    matched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    leftover_qty: Mapped[Decimal] = mapped_column(QTY, default=Decimal(0), server_default="0")
    leftover_option: Mapped[str | None] = mapped_column(Text)
    written_off_qty: Mapped[Decimal] = mapped_column(QTY, default=Decimal(0), server_default="0")
    loss_amount: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0), server_default="0")
    loss_on: Mapped[date | None] = mapped_column(Date)  # 손실 처리일 (그달 손실)

    item: Mapped[Item] = relationship(lazy="joined")


# 상태가 바뀌면 진행 기록에 저절로 한 줄 (12/15)
from app.domain.material import rules as _rules  # noqa: E402

track_status("purchase_order", _rules.PO_STATUS)
