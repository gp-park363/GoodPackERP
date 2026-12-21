"""정산·월 마감 (설계서 12장·16.2·17.6, 개발 계획 M6).

- 정산: 매입(입고 수량 × 발주 단가) / 외주(받는 쪽 확인 수량 × 단가, 최소 정산). 월·협력사별.
- 월 마감: 매출 → 정산 → 실사 → 원가 확정 → 잠금 순서. 잠긴 달의 날짜로는 입고·실적·출하를 못 한다.
- Job 원가·배부는 실적·Lot 사용 이력에서 그때그때 계산하고, 원가 확정 때 완제품 Lot 단가로 고정한다.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.activity import track_status
from app.core.db import AuditMixin, Base, IdMixin, VersionMixin
from app.domain.masterdata.models import MONEY, QTY, UNIT_PRICE, Partner

# 매입은 발주한 쪽으로 나눈다 (12/18): sheet = 원지·원단·구매품(영업), sub = 부자재·부속품(관리)
SETTLEMENT_KINDS = ("sheet", "sub", "outsource")
SETTLEMENT_KIND_LABEL = {
    "sheet": "매입 · 원지·원단",
    "sub": "매입 · 부자재·부속품",
    "outsource": "외주",
}
SETTLEMENT_STATUSES = ("draft", "confirmed")
SETTLEMENT_STATUS_LABEL = {"draft": "작성", "confirmed": "확정"}


class Settlement(IdMixin, AuditMixin, VersionMixin, Base):
    """월·협력사별 정산서. 작성(다시 만들 수 있음) → 확정 (협력사 확인은 2차)."""

    __tablename__ = "settlement"
    __table_args__ = (
        UniqueConstraint("month", "partner_id", "kind"),
        CheckConstraint(f"kind IN {SETTLEMENT_KINDS}", name="kind"),
        CheckConstraint(f"status IN {SETTLEMENT_STATUSES}", name="status"),
    )

    month: Mapped[str] = mapped_column(Text, index=True)  # YYYY-MM
    partner_id: Mapped[int] = mapped_column(ForeignKey("partner.id"))
    kind: Mapped[str] = mapped_column(Text)
    amount: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    status: Mapped[str] = mapped_column(Text, default="draft")
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(Text)

    partner: Mapped[Partner] = relationship(lazy="joined")
    lines: Mapped[list[SettlementLine]] = relationship(
        lazy="selectin", cascade="all, delete-orphan", order_by="SettlementLine.id"
    )


class SettlementLine(IdMixin, Base):
    """정산 근거 한 줄: 입고(납품 일정) 또는 외주 발주."""

    __tablename__ = "settlement_line"

    settlement_id: Mapped[int] = mapped_column(ForeignKey("settlement.id"), index=True)
    delivery_id: Mapped[int | None] = mapped_column(ForeignKey("po_delivery.id"))
    outsource_order_id: Mapped[int | None] = mapped_column(ForeignKey("outsource_order.id"))
    ref: Mapped[str] = mapped_column(Text)  # 발주·외주 번호 (표시용)
    description: Mapped[str] = mapped_column(Text)
    qty: Mapped[Decimal] = mapped_column(QTY)
    unit_code: Mapped[str] = mapped_column(Text)
    unit_price: Mapped[Decimal] = mapped_column(UNIT_PRICE)
    amount: Mapped[Decimal] = mapped_column(MONEY)
    note: Mapped[str | None] = mapped_column(Text)  # 최소 정산 적용 등


CLOSE_STEPS = ("sales", "settle", "count", "cost", "lock")


class MonthClose(IdMixin, AuditMixin, VersionMixin, Base):
    """월 마감 진행 (12.5): 단계마다 완료 시각·사람을 남긴다. 잠금을 풀면 사유를 남긴다."""

    __tablename__ = "month_close"

    month: Mapped[str] = mapped_column(Text, unique=True)  # YYYY-MM
    sales_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    settle_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    count_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cost_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lock_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_by: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))
    revenue: Mapped[Decimal | None] = mapped_column(MONEY)  # 매출 확정 때 합계
    loss: Mapped[Decimal | None] = mapped_column(MONEY)  # 원가 확정 때 그달 손실 원가 합계
    count_note: Mapped[str | None] = mapped_column(Text)  # 실사 메모 (부자재 월 실사는 보완 단계)
    note: Mapped[str | None] = mapped_column(Text)

    def done(self, step: str) -> bool:
        return getattr(self, f"{step}_at") is not None


class CostSnapshot(IdMixin, Base):
    """원가 확정 때 Job × 품목 원가를 남긴다 (견적 대비 실제·손익 리포트의 확정값)."""

    __tablename__ = "cost_snapshot"
    __table_args__ = (UniqueConstraint("job_id", "item_id"),)

    month: Mapped[str] = mapped_column(Text, index=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("job.id"), index=True)
    order_line_id: Mapped[int | None] = mapped_column(ForeignKey("sales_order_line.id"))
    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"))
    qty: Mapped[Decimal] = mapped_column(QTY)  # 완성 양품
    material: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    plate: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    process: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    outsource: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    component: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    loss: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    total: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    unit_cost: Mapped[Decimal] = mapped_column(UNIT_PRICE, default=Decimal(0))
    fixed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


track_status("settlement", SETTLEMENT_STATUS_LABEL)  # 12/21: 문서 조회 이력용
