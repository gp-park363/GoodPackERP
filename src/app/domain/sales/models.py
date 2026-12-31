"""견적·디자인·발주서 (설계서 7·10.2·13장, 개발 계획 M2).

상태값·선택지는 rules.py 표가 기준이다. DB 제약은 그 표와 같게 둔다.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.activity import ActivityMixin, track_status
from app.core.db import AuditMixin, Base, IdMixin, VersionMixin
from app.core.files import FileObject
from app.domain.masterdata.models import (
    MONEY,
    QTY,
    RATE,
    UNIT_PRICE,
    Customer,
    CustomerAddress,
    DielineSet,
    Item,
    Layout,
    Process,
    ProcessDetail,
)
from app.domain.masterdata.sheet_size import (
    LINER_PAIR,
    SIZE_PAIR,
    LinerSizeMixin,
    SheetSize,
    SheetSizeMixin,
    sizes_text,
)

# ---------------------------------------------------------------- 견적 (13장)


class Quote(IdMixin, AuditMixin, VersionMixin, ActivityMixin, Base):
    __tablename__ = "quote"
    __table_args__ = (
        CheckConstraint("status IN ('draft','sent','confirmed','won','lost')", name="status"),
        CheckConstraint(
            "lost_kind IS NULL OR lost_kind IN ('price','due','spec','etc')", name="lost_kind"
        ),
        CheckConstraint("valid_kind IN ('price','month','date')", name="valid_kind"),
    )

    code: Mapped[str] = mapped_column(Text, unique=True)  # QT-날짜-일련 (미결 28)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customer.id"), index=True)
    # 납품 주소 (box_cals 이식, 12/31): 고객 납품 주소 중에서. 주소를 지우면 비운다
    address_id: Mapped[int | None] = mapped_column(
        ForeignKey("customer_address.id", ondelete="SET NULL")
    )
    quote_date: Mapped[date] = mapped_column(Date)
    valid_until: Mapped[date | None] = mapped_column(Date)
    # 유효 기간 (12/31): price 원자재 가격 변동 전까지(valid_until 비움) / month 한 달 / date 날짜
    valid_kind: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, default="draft")
    margin_rate: Mapped[Decimal] = mapped_column(RATE)  # 목표 마진율
    # 실주 사유 구분 (12/21, rules.LOST_KIND)과 자세한 내용. 상태가 실주일 때만 뜻이 있다
    lost_kind: Mapped[str | None] = mapped_column(Text)
    lost_reason: Mapped[str | None] = mapped_column(Text)
    note: Mapped[str | None] = mapped_column(Text)
    default_tiers: Mapped[str | None] = mapped_column(Text)  # 수량 구간 기본값 (12/15)

    customer: Mapped[Customer] = relationship(lazy="joined")
    address: Mapped[CustomerAddress | None] = relationship()
    lines: Mapped[list[QuoteLine]] = relationship(
        cascade="all, delete-orphan", order_by="QuoteLine.seq", lazy="selectin"
    )
    # 12/29 흐름 개편 2단계: 견적 박스와 견적 안 (quote_sheet)
    boxes: Mapped[list[QuoteBox]] = relationship(
        cascade="all, delete-orphan", order_by="QuoteBox.seq", lazy="selectin"
    )
    options: Mapped[list[QuoteOption]] = relationship(
        cascade="all, delete-orphan", order_by="QuoteOption.seq", lazy="selectin"
    )


class QuoteBox(IdMixin, AuditMixin, Base):
    """견적 박스 (12/29 흐름 개편 2단계): 견적 등록 때 넣는 박스 = 견적품(임시 코드 품목).
    박스 정보(제품명·장×폭×고·박스 유형·특이사항)는 품목에 있다. 칼선의 박스와 같다.
    원지·원단(12/30)은 고객이 바라는 자재라 견적 박스에: 새 안의 처음 원지/원단이 된다.
    재질·뒤 원지·고른 배치와 칼사이즈(12/31 box_cals 이식)도 새 안의 처음 값이다.
    칼사이즈는 치수로 계산한 추정값이고, 확정 칼사이즈는 목형실의 칼선에 있다."""

    __tablename__ = "quote_box"
    __table_args__ = (
        UniqueConstraint("quote_id", "item_id"),
        CheckConstraint("pad_grain IN ('length','width')", name="pad_grain"),
    )

    quote_id: Mapped[int] = mapped_column(ForeignKey("quote.id", ondelete="CASCADE"), index=True)
    seq: Mapped[int] = mapped_column(Integer, default=10)
    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"))
    paper_item_id: Mapped[int | None] = mapped_column(ForeignKey("item.id"))  # 원지 (P)
    board_item_id: Mapped[int | None] = mapped_column(ForeignKey("item.id"))  # 원단 (S)
    material: Mapped[str | None] = mapped_column(Text)  # 형태마다 고를 수 있는 재질
    back_item_id: Mapped[int | None] = mapped_column(ForeignKey("item.id"))  # 뒤 원지 (P)
    grid_cols: Mapped[int | None] = mapped_column(Integer)  # 고른 배치 가로 × 세로
    grid_rows: Mapped[int | None] = mapped_column(Integer)
    turned: Mapped[bool | None] = mapped_column(Boolean)  # 칼사이즈의 장·폭을 바꿔 앉힘
    blank_length: Mapped[int | None] = mapped_column(Integer)
    blank_width: Mapped[int | None] = mapped_column(Integer)
    # 패드의 결·골 방향: length 장 / width 폭, 비우면 상관없음. 넣을 박스·장수는 구성품에
    pad_grain: Mapped[str | None] = mapped_column(Text)

    item: Mapped[Item] = relationship(lazy="joined", foreign_keys=[item_id])
    paper_item: Mapped[Item | None] = relationship(foreign_keys=[paper_item_id])
    board_item: Mapped[Item | None] = relationship(foreign_keys=[board_item_id])
    back_item: Mapped[Item | None] = relationship(foreign_keys=[back_item_id])


class QuoteOption(IdMixin, AuditMixin, SheetSizeMixin, LinerSizeMixin, Base):
    """견적 안 (12/29): 원지/원단 × 인쇄·코팅·후가공 × 박스 구성. 판배열과 상관없이 영업이 계산한다.
    박스 구성(박스·조)은 boxes, 공정(코팅·후가공 포함)은 processes. 확정 때 고른 안은 chosen."""

    __tablename__ = "quote_option"
    __table_args__ = (
        CheckConstraint(
            "print_method IS NULL OR print_method IN ('offset','flexo','uv','none')",
            name="print_method",
        ),
        CheckConstraint("back_method IN ('offset','flexo','uv')", name="back_method"),
        CheckConstraint("press IN ('dg','hl')", name="press"),
        CheckConstraint("ratio_basis IN ('area')", name="ratio_basis"),
        CheckConstraint("sheet_basis IN ('spare','order')", name="sheet_basis"),
        CheckConstraint(SIZE_PAIR, name="sheet_size"),
        CheckConstraint(LINER_PAIR, name="liner_size"),
    )

    quote_id: Mapped[int] = mapped_column(ForeignKey("quote.id", ondelete="CASCADE"), index=True)
    seq: Mapped[int] = mapped_column(Integer, default=1)
    name: Mapped[str] = mapped_column(Text)
    # 원지·원단 조합(원지만/원단만/원지+원단)·싸바리: 처음 공정(표준 공정 순서)이 정해진다
    production_type: Mapped[str | None] = mapped_column(Text)
    sabari: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    sheet_item_id: Mapped[int | None] = mapped_column(ForeignKey("item.id"))
    sheet_price: Mapped[Decimal] = mapped_column(UNIT_PRICE, default=Decimal(0))  # 매당
    liner_item_id: Mapped[int | None] = mapped_column(ForeignKey("item.id"))  # 합지 원단
    liner_price: Mapped[Decimal] = mapped_column(UNIT_PRICE, default=Decimal(0))  # 매당
    print_method: Mapped[str | None] = mapped_column(Text)
    front_colors: Mapped[int | None] = mapped_column(Integer)
    front_spot: Mapped[int | None] = mapped_column(Integer)
    back_colors: Mapped[int | None] = mapped_column(Integer)
    back_spot: Mapped[int | None] = mapped_column(Integer)
    plate_price: Mapped[Decimal] = mapped_column(UNIT_PRICE, default=Decimal(0))
    # 영업이 고친 판 단가. 비우면 기준 판 단가. 계산에 쓰는 값은 plate_price (12/31)
    plate_fixed: Mapped[Decimal | None] = mapped_column(UNIT_PRICE)
    spare_sheets: Mapped[int] = mapped_column(Integer, default=0)
    freight: Mapped[Decimal] = mapped_column(
        MONEY, default=Decimal(0), server_default="0"
    )  # 운송비 기본값. 수량 구간마다 금액은 freights
    excluded: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    chosen: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    note: Mapped[str | None] = mapped_column(Text)
    # ---- box_cals 이식 (12/31)
    back_item_id: Mapped[int | None] = mapped_column(ForeignKey("item.id"))  # 뒤 원지
    back_price: Mapped[Decimal] = mapped_column(UNIT_PRICE, default=Decimal(0), server_default="0")
    back_length: Mapped[int | None] = mapped_column(Integer)
    back_width: Mapped[int | None] = mapped_column(Integer)
    front_special: Mapped[int | None] = mapped_column(Integer)  # 특별색
    back_special: Mapped[int | None] = mapped_column(Integer)
    back_method: Mapped[str | None] = mapped_column(Text)  # 인쇄 2의 방식. 비우면 인쇄 1과 같다
    press: Mapped[str | None] = mapped_column(Text)  # 인쇄 판형. 비우면 크기로 정함
    grid_cols: Mapped[int | None] = mapped_column(Integer)  # 배치 가로 × 세로
    grid_rows: Mapped[int | None] = mapped_column(Integer)
    turned: Mapped[bool | None] = mapped_column(Boolean)  # 칼사이즈의 장·폭을 바꿔 앉힘
    blank_length: Mapped[int | None] = mapped_column(Integer)  # 배치한 칼사이즈 (추정값)
    blank_width: Mapped[int | None] = mapped_column(Integer)
    # 합판에서 고른 배치: {"stacked": 위아래인가, "grids": {박스 품목 id: [가로, 세로]}}
    nest: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    # 조·칼사이즈를 가져온 확정 칼선 안 (12/31). 배치를 다시 고르거나 조를 고치면 비운다
    dieline_id: Mapped[int | None] = mapped_column(ForeignKey("dieline.id"))
    # 합판 비용을 나누는 기준: 비우면 조 수, area = 칼사이즈 면적
    ratio_basis: Mapped[str | None] = mapped_column(Text)
    # 종이값을 계산하는 매수: 비우면 필요한 매수, spare = 여분 포함, order = 발주 단위로 올림
    sheet_basis: Mapped[str | None] = mapped_column(Text)
    # 영업이 정한 여분·발주 단위 (자재 = sheet·liner·back, 없으면 자동):
    # {"spare": {자재: {필요한 매수: 여분}}, "unit": {자재: 발주 단위}}
    sheet_extra: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    # 합판에서 수량 구간을 적용하는 박스. 비우면 첫 박스
    base_item_id: Mapped[int | None] = mapped_column(ForeignKey("item.id"))

    sheet_item: Mapped[Item | None] = relationship(foreign_keys=[sheet_item_id], lazy="joined")
    liner_item: Mapped[Item | None] = relationship(foreign_keys=[liner_item_id], lazy="joined")
    back_item: Mapped[Item | None] = relationship(foreign_keys=[back_item_id], lazy="joined")
    boxes: Mapped[list[QuoteOptionBox]] = relationship(
        cascade="all, delete-orphan", order_by="QuoteOptionBox.seq", lazy="selectin"
    )
    processes: Mapped[list[QuoteOptionProcess]] = relationship(
        cascade="all, delete-orphan", order_by="QuoteOptionProcess.seq", lazy="selectin"
    )
    freights: Mapped[list[QuoteOptionFreight]] = relationship(
        cascade="all, delete-orphan", order_by="QuoteOptionFreight.qty", lazy="selectin"
    )
    extras: Mapped[list[QuoteOptionExtra]] = relationship(
        cascade="all, delete-orphan", order_by="QuoteOptionExtra.seq", lazy="selectin"
    )
    pads: Mapped[list[QuoteOptionPad]] = relationship(
        cascade="all, delete-orphan", order_by="QuoteOptionPad.seq", lazy="selectin"
    )

    @property
    def back_size(self) -> SheetSize:
        return SheetSize(self.back_length, self.back_width)


class QuoteOptionBox(IdMixin, AuditMixin, Base):
    """안의 박스 구성 한 줄: 박스·조·배부 비율(조 수로 자동)·구성비·준비비, 확정 수량·단가."""

    __tablename__ = "quote_option_box"
    __table_args__ = (
        UniqueConstraint("option_id", "item_id"),
        CheckConstraint("prep_billing IN ('separate','included','free')", name="prep_billing"),
    )

    option_id: Mapped[int] = mapped_column(
        ForeignKey("quote_option.id", ondelete="CASCADE"), index=True
    )
    seq: Mapped[int] = mapped_column(Integer, default=10)
    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"))
    up: Mapped[int] = mapped_column(Integer, default=1)
    allocation_ratio: Mapped[Decimal] = mapped_column(RATE, default=Decimal(1))
    component_unit_cost: Mapped[Decimal] = mapped_column(UNIT_PRICE, default=Decimal(0))
    prep_cost: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))  # = Σ prep_fees
    prep_billing: Mapped[str] = mapped_column(Text, default="separate")
    # 포장은 안마다 다를 수 있다 (12/31). 확정하면 품목에 적는다
    bundle_qty: Mapped[int | None] = mapped_column(Integer)  # 박스당 개수
    pallet_bundles: Mapped[int | None] = mapped_column(Integer)  # 파렛트당 박스 수
    confirmed_qty: Mapped[int | None] = mapped_column(Integer)
    confirmed_price: Mapped[Decimal | None] = mapped_column(UNIT_PRICE)

    item: Mapped[Item] = relationship(lazy="joined")
    tiers: Mapped[list[QuoteOptionTier]] = relationship(
        cascade="all, delete-orphan", order_by="QuoteOptionTier.qty", lazy="selectin"
    )
    prep_fees: Mapped[list[PrepFee]] = relationship(
        cascade="all, delete-orphan", order_by="PrepFee.seq", lazy="selectin"
    )


class QuoteOptionProcess(IdMixin, AuditMixin, Base):
    """안의 공정 한 줄 (12/29 결정: 안마다 공정 목록). item_id가 비면 시트(판) 공정,
    박스를 고르면 그 박스의 공정(분할 뒤: 접착·조립 …). 3b에서 발주서 공정의 처음 값이 된다."""

    __tablename__ = "quote_option_process"
    __table_args__ = (CheckConstraint("custom_basis IN ('sheet','ea')", name="custom_basis"),)

    option_id: Mapped[int] = mapped_column(
        ForeignKey("quote_option.id", ondelete="CASCADE"), index=True
    )
    seq: Mapped[int] = mapped_column(Integer, default=10)
    process_code: Mapped[str] = mapped_column(ForeignKey("process.code"))
    process_detail_id: Mapped[int | None] = mapped_column(ForeignKey("process_detail.id"))
    item_id: Mapped[int | None] = mapped_column(ForeignKey("item.id"))
    is_outsourced: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    partner_id: Mapped[int | None] = mapped_column(ForeignKey("partner.id"))
    loss_rate: Mapped[Decimal | None] = mapped_column(RATE)  # 비우면 공정단가표 기본값
    unit_price: Mapped[Decimal | None] = mapped_column(UNIT_PRICE)  # 비우면 공정단가표 단가 (12/30)
    # 뒷면(뒤 원지)에 하는 시트 공정 (12/31)
    on_back: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # 직접 이름을 넣은 후가공: 이름과 단가 기준 (sheet 통당 / ea 박스당)
    custom_name: Mapped[str | None] = mapped_column(Text)
    custom_basis: Mapped[str | None] = mapped_column(Text)

    process: Mapped[Process] = relationship(lazy="joined")
    detail: Mapped[ProcessDetail | None] = relationship(lazy="joined")
    item: Mapped[Item | None] = relationship(lazy="joined")

    @property
    def label(self) -> str:
        detail = self.detail.name if self.detail else self.custom_name
        name = self.process.name + (f" {detail}" if detail else "")
        return f"{name} (뒤)" if self.on_back else name


class QuoteOptionTier(IdMixin, AuditMixin, Base):
    """안 박스 × 수량 구간 계산 결과 (calc.quote). 입력이 바뀌면 다시 계산해 덮어쓴다."""

    __tablename__ = "quote_option_tier"
    __table_args__ = (UniqueConstraint("box_id", "qty"),)

    box_id: Mapped[int] = mapped_column(
        ForeignKey("quote_option_box.id", ondelete="CASCADE"), index=True
    )
    qty: Mapped[int] = mapped_column(Integer)
    sheets: Mapped[int] = mapped_column(Integer, default=0)
    material_cost: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    plate_cost: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    process_cost: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    raw_material_cost: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    component_cost: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    prep_cost: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    freight_cost: Mapped[Decimal] = mapped_column(
        MONEY, default=Decimal(0), server_default="0"
    )  # 운송비 몫
    total_cost: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    unit_cost: Mapped[Decimal] = mapped_column(UNIT_PRICE, default=Decimal(0))
    unit_price: Mapped[Decimal] = mapped_column(UNIT_PRICE, default=Decimal(0))
    amount: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    price_override: Mapped[Decimal | None] = mapped_column(UNIT_PRICE)  # 영업이 조정한 단가
    detail: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSONB(none_as_null=True)
    )  # 계산 근거 (적용 단가·식, 12/31)


class QuoteOptionFreight(IdMixin, AuditMixin, Base):
    """안 × 수량 구간 운송비 (12/31). override는 영업이 고친 금액."""

    __tablename__ = "quote_option_freight"
    __table_args__ = (UniqueConstraint("option_id", "qty"),)

    option_id: Mapped[int] = mapped_column(
        ForeignKey("quote_option.id", ondelete="CASCADE"), index=True
    )
    qty: Mapped[int] = mapped_column(Integer)
    pallets: Mapped[int | None] = mapped_column(Integer)
    amount: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    override: Mapped[Decimal | None] = mapped_column(MONEY)
    source: Mapped[str] = mapped_column(Text, default="")  # 금액이 나온 까닭

    @property
    def value(self) -> Decimal:
        return self.override if self.override is not None else self.amount


class QuoteOptionExtra(IdMixin, AuditMixin, Base):
    """안의 부속 한 줄 또는 카톤(basis = pack) (12/31). 원가의 구성비에 더한다.
    item_id가 비면 안 전체. part_id = 고른 부속품 품목 (직접 이름을 넣으면 비움)."""

    __tablename__ = "quote_option_extra"
    __table_args__ = (CheckConstraint("basis IN ('fixed','ea','sheet','pack')", name="basis"),)

    option_id: Mapped[int] = mapped_column(
        ForeignKey("quote_option.id", ondelete="CASCADE"), index=True
    )
    seq: Mapped[int] = mapped_column(Integer, default=10)
    item_id: Mapped[int | None] = mapped_column(ForeignKey("item.id"))
    name: Mapped[str] = mapped_column(Text)
    basis: Mapped[str] = mapped_column(Text, default="ea")
    unit_price: Mapped[Decimal] = mapped_column(UNIT_PRICE, default=Decimal(0))
    part_id: Mapped[int | None] = mapped_column(ForeignKey("item.id"))


class QuoteOptionPad(IdMixin, AuditMixin, Base):
    """안의 박스 속지 한 줄 (12/31): 구매는 개당 단가, 제작은 종이값 + 개당 가공비.
    up·시트·sheet_price는 종이와 크기를 고를 때 계산해 둔다.
    판에 앉혀 만드는 패드는 여기가 아니라 견적 박스 + 구성품(product_component)이다."""

    __tablename__ = "quote_option_pad"
    __table_args__ = (CheckConstraint("source IN ('make','buy')", name="source"),)

    option_id: Mapped[int] = mapped_column(
        ForeignKey("quote_option.id", ondelete="CASCADE"), index=True
    )
    seq: Mapped[int] = mapped_column(Integer, default=10)
    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"))  # 넣을 박스
    name: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text, default="buy")
    per_box: Mapped[int] = mapped_column(Integer, default=1)  # 박스 하나에 넣는 장수
    unit_price: Mapped[Decimal] = mapped_column(UNIT_PRICE, default=Decimal(0))
    sheet_item_id: Mapped[int | None] = mapped_column(ForeignKey("item.id"))
    length: Mapped[int | None] = mapped_column(Integer)
    width: Mapped[int | None] = mapped_column(Integer)
    up: Mapped[int | None] = mapped_column(Integer)
    sheet_length: Mapped[int | None] = mapped_column(Integer)
    sheet_width: Mapped[int | None] = mapped_column(Integer)
    sheet_price: Mapped[Decimal] = mapped_column(UNIT_PRICE, default=Decimal(0))

    sheet_item: Mapped[Item | None] = relationship(foreign_keys=[sheet_item_id], lazy="joined")


class QuoteLine(IdMixin, AuditMixin, SheetSizeMixin, LinerSizeMixin, Base):
    """견적 품목 한 줄 (13.1). 판 구성·조·배부 비율이 발주서·Job까지 이어진다.
    시트 장·폭 = 산출할 때의 판 구성 시트, 판 구성이 없으면 제품 규격 (12/20).
    liner_* = 합지 원단 규격 (원지와 다를 수 있다)."""

    __tablename__ = "quote_line"
    __table_args__ = (
        CheckConstraint("prep_billing IN ('separate','included','free')", name="prep_billing"),
        CheckConstraint(SIZE_PAIR, name="sheet_size"),
        CheckConstraint(LINER_PAIR, name="liner_size"),
    )

    quote_id: Mapped[int] = mapped_column(ForeignKey("quote.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer, default=10)
    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"))
    layout_id: Mapped[int | None] = mapped_column(ForeignKey("layout.id"))
    up: Mapped[int] = mapped_column(Integer, default=1)
    allocation_ratio: Mapped[Decimal] = mapped_column(RATE, default=Decimal(1))
    sheet_item_id: Mapped[int | None] = mapped_column(ForeignKey("item.id"))
    sheet_price: Mapped[Decimal] = mapped_column(UNIT_PRICE, default=Decimal(0))  # 매당
    liner_item_id: Mapped[int | None] = mapped_column(ForeignKey("item.id"))  # 합지 원단
    liner_price: Mapped[Decimal] = mapped_column(UNIT_PRICE, default=Decimal(0))  # 매당
    spare_sheets: Mapped[int] = mapped_column(Integer, default=0)
    plates: Mapped[int] = mapped_column(Integer, default=0)
    plate_price: Mapped[Decimal] = mapped_column(UNIT_PRICE, default=Decimal(0))
    component_unit_cost: Mapped[Decimal] = mapped_column(UNIT_PRICE, default=Decimal(0))
    # 준비비 (12/24): 영업이 정한다. 12/26부터 항목을 골라 더한다(prep_fees). prep_cost = 합
    prep_cost: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    prep_billing: Mapped[str] = mapped_column(Text, default="separate")  # 미결 20
    # 영업이 준비비를 직접 고쳤으면 True: 판 묶음이 바뀌어도 기준 단가로 다시 채우지 않는다
    prep_manual: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    design_id: Mapped[int | None] = mapped_column(ForeignKey("design.id"))
    note: Mapped[str | None] = mapped_column(Text)
    # 산출 기준 (v1.4 3.12): 그때의 사양 차수, 인쇄 사양(confirmed/requested),
    # 판 구성(confirmed/draft). 지금과 다르면 '다시 산출해 주세요'
    spec_rev: Mapped[int | None] = mapped_column(Integer)
    print_basis: Mapped[str | None] = mapped_column(Text)
    layout_basis: Mapped[str | None] = mapped_column(Text)

    item: Mapped[Item] = relationship(foreign_keys=[item_id], lazy="joined")
    layout: Mapped[Layout | None] = relationship(lazy="joined")
    sheet_item: Mapped[Item | None] = relationship(foreign_keys=[sheet_item_id], lazy="joined")
    liner_item: Mapped[Item | None] = relationship(foreign_keys=[liner_item_id], lazy="joined")
    tiers: Mapped[list[QuoteTier]] = relationship(
        cascade="all, delete-orphan", order_by="QuoteTier.qty", lazy="selectin"
    )
    prep_fees: Mapped[list[PrepFee]] = relationship(
        cascade="all, delete-orphan", order_by="PrepFee.seq", lazy="selectin"
    )

    @property
    def sizes_text(self) -> str:
        return sizes_text(self.size, self.liner_size)

    def size_of(self, which: str) -> SheetSize:
        """단가를 잡는 규격: sheet(시트) / liner(합지 원단)."""
        return self.liner_size if which == "liner" else self.size


class QuoteVersion(IdMixin, AuditMixin, Base):
    """견적 차수 (v1.4 3.12): 제출할 때마다 고객에게 보낸 내용을 스냅샷으로 남긴다.
    snapshot = {"valid_until", "margin_rate", "lines": [{item, spec_rev,
    tiers: [{qty, unit_price, amount}]}]}"""

    __tablename__ = "quote_version"
    __table_args__ = (UniqueConstraint("quote_id", "ver_no"),)

    quote_id: Mapped[int] = mapped_column(ForeignKey("quote.id"), index=True)
    ver_no: Mapped[int] = mapped_column(Integer)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)


class QuoteTier(IdMixin, AuditMixin, Base):
    """수량 구간별 산출 결과 (13.2). 입력이 바뀌면 다시 계산해 덮어쓴다."""

    __tablename__ = "quote_tier"
    __table_args__ = (UniqueConstraint("line_id", "qty"),)

    line_id: Mapped[int] = mapped_column(ForeignKey("quote_line.id"), index=True)
    qty: Mapped[int] = mapped_column(Integer)
    sheets: Mapped[int] = mapped_column(Integer, default=0)
    material_cost: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    plate_cost: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    process_cost: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))  # 가공비 + 원료비
    raw_material_cost: Mapped[Decimal] = mapped_column(
        MONEY, default=Decimal(0), server_default="0"
    )  # 공정비 중 원료비 (v1.4 3.4)
    component_cost: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    prep_cost: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    total_cost: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    unit_cost: Mapped[Decimal] = mapped_column(UNIT_PRICE, default=Decimal(0))
    unit_price: Mapped[Decimal] = mapped_column(UNIT_PRICE, default=Decimal(0))
    amount: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    price_override: Mapped[Decimal | None] = mapped_column(UNIT_PRICE)  # 영업이 조정한 단가


# ---------------------------------------------------------------- 디자인 PP01 (10.2)


class Design(IdMixin, AuditMixin, VersionMixin, ActivityMixin, Base):
    """디자인 버전. 품목 × 버전 하나가 한 행 (`F001050002300-D01-02`, 변경 검토 2.7).

    앞 2자리 = 업체 공급 데이터(업체가 새 데이터를 주면 +1, 뒤는 00부터),
    뒤 2자리 = 내부 수정. version은 만든 순서(정렬·최신 판단용)."""

    __tablename__ = "design"
    __table_args__ = (
        UniqueConstraint("item_id", "version"),
        CheckConstraint(
            "status IN ('received','working','sent','revision','confirmed','fixed','stopped')",
            name="status",
        ),
        CheckConstraint("source IN ('inhouse','outsource','customer')", name="source"),
        CheckConstraint("fee_billing IN ('separate','included','free')", name="fee_billing"),
    )

    code: Mapped[str] = mapped_column(Text, unique=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    vendor_ver: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    edit_ver: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    quote_line_id: Mapped[int | None] = mapped_column(
        ForeignKey("quote_line.id", use_alter=True, name="fk_design_quote_line_id_quote_line")
    )
    request_item_id: Mapped[int | None] = mapped_column(
        ForeignKey(
            "design_request_item.id",
            use_alter=True,
            name="fk_design_request_item_id_design_request_item",
        ),
        index=True,
    )
    status: Mapped[str] = mapped_column(Text, default="received")
    source: Mapped[str] = mapped_column(Text, default="inhouse")
    due_date: Mapped[date | None] = mapped_column(Date)  # 고객 희망 납기 (컨펌 대기 경고 기준)
    # 인쇄 사양
    print_method: Mapped[str | None] = mapped_column(Text)
    front_colors: Mapped[int | None] = mapped_column(Integer)
    front_spot: Mapped[int | None] = mapped_column(Integer)
    back_colors: Mapped[int | None] = mapped_column(Integer)
    back_spot: Mapped[int | None] = mapped_column(Integer)
    spot_numbers: Mapped[str | None] = mapped_column(Text)  # 별색 번호
    # 출력실 (변경 검토 2.4): 교정지 번호·별색 데이터는 디자인 버전마다
    proof_no: Mapped[str | None] = mapped_column(Text)
    spot_data: Mapped[str | None] = mapped_column(Text)  # 별색 번호·배합 등
    finishing: Mapped[str | None] = mapped_column(Text)  # 후가공 위치 (박·형압·코팅)
    change_summary: Mapped[str | None] = mapped_column(Text)  # 이전 버전 대비 바뀐 내용
    # 담당·비용
    designer_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))
    design_fee: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    fee_billing: Mapped[str] = mapped_column(Text, default="separate")  # 미결 20·22
    # 컨펌 (인쇄 사고 시 근거: 일시·컨펌자·시안 파일을 고정 보관)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirmed_by_name: Mapped[str | None] = mapped_column(Text)  # 고객 담당자
    confirmed_file_id: Mapped[int | None] = mapped_column(ForeignKey("file_object.id"))
    # 디자인 파일(원본 데이터)은 12/25부터 design_file (디자인 › 디자인 파일)
    fixed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(Text)

    item: Mapped[Item] = relationship(lazy="joined")
    proofs: Mapped[list[DesignProof]] = relationship(
        cascade="all, delete-orphan", order_by="DesignProof.round", lazy="selectin"
    )

    @property
    def ver_label(self) -> str:
        """화면 표시: D01-02."""
        return f"D{self.vendor_ver:02d}-{self.edit_ver:02d}"


class CipData(IdMixin, AuditMixin, Base):
    """CIP 데이터 (인쇄기 잉크량, 변경 검토 2.4). 판배열마다 = 판 구성 × 디자인 버전.
    재주문에서 판 구성과 디자인 버전이 같으면 그대로 다시 쓴다. 디자인부 출력실이 관리."""

    __tablename__ = "cip_data"
    __table_args__ = (UniqueConstraint("layout_id", "design_id"),)

    layout_id: Mapped[int] = mapped_column(ForeignKey("layout.id"), index=True)
    design_id: Mapped[int] = mapped_column(ForeignKey("design.id"), index=True)
    data: Mapped[str | None] = mapped_column(Text)  # CIP 파일 이름·번호 등
    file_id: Mapped[int | None] = mapped_column(ForeignKey("file_object.id"))
    note: Mapped[str | None] = mapped_column(Text)

    layout: Mapped[Layout] = relationship(lazy="joined")


class DesignProof(IdMixin, AuditMixin, Base):
    """교정 이력: 회차, 발송일, 회신일, 수정 내용, 컨펌자."""

    __tablename__ = "design_proof"
    __table_args__ = (
        UniqueConstraint("design_id", "round"),
        CheckConstraint("result IS NULL OR result IN ('revision','confirmed')", name="result"),
    )

    design_id: Mapped[int] = mapped_column(ForeignKey("design.id"), index=True)
    round: Mapped[int] = mapped_column(Integer)
    sent_on: Mapped[date] = mapped_column(Date)
    file_id: Mapped[int | None] = mapped_column(ForeignKey("file_object.id"))  # 시안
    replied_on: Mapped[date | None] = mapped_column(Date)
    result: Mapped[str | None] = mapped_column(Text)
    changes: Mapped[str | None] = mapped_column(Text)  # 수정 요청 내용
    replied_by: Mapped[str | None] = mapped_column(Text)  # 고객 담당자
    spec_rev: Mapped[int | None] = mapped_column(Integer)  # 시안 기준 사양 차수 (v1.4 3.2)


class DesignFile(IdMixin, AuditMixin, Base):
    """디자인·목형 파일 (12/25 디자인·목형 메뉴 정리): 고객 파일은 의뢰에(영업이 의뢰할 때 첨부),
    디자인 파일·후가공 금형 파일·기타는 디자인 작업에 붙는다. 고객·제품에는 붙이지 않는다.
    목형 파일(고객 도면·판배열 파일·칼선 도면·기타)은 판에 붙는다 (목형실이 올림).
    다시 올려도 지우지 않고, 바뀐 파일은 replaced_at이 찬다 (지난 파일)."""

    __tablename__ = "design_file"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('customer','design','tooling','etc',"
            "'die_customer','layout','cutline','die_etc','quote')",
            name="kind",
        ),
        CheckConstraint(
            "(kind = 'quote' AND quote_id IS NOT NULL)"
            " OR (kind = 'customer' AND request_id IS NOT NULL)"
            " OR (kind IN ('die_customer','layout','cutline','die_etc')"
            " AND (layout_id IS NOT NULL OR dieline_set_id IS NOT NULL))"
            " OR (kind IN ('design','tooling','etc') AND design_id IS NOT NULL)",
            name="owner",
        ),
    )

    kind: Mapped[str] = mapped_column(Text)
    # 견적 파일 (12/29 흐름 개편 2단계): 견적 등록 때 영업이 올리는 일러스트·사진 (kind quote)
    quote_id: Mapped[int | None] = mapped_column(ForeignKey("quote.id"), index=True)
    request_id: Mapped[int | None] = mapped_column(ForeignKey("design_request.id"), index=True)
    design_id: Mapped[int | None] = mapped_column(ForeignKey("design.id"), index=True)
    # 목형 파일이 붙는 판 (12/25). 목형 의뢰 판에서 올렸으면 request_id도 남긴다 (어디서 왔는지)
    layout_id: Mapped[int | None] = mapped_column(ForeignKey("layout.id"), index=True)
    # 목형 파일은 칼선에 붙는다 (12/29). 합판 도면(layout)·판배열 칼선 CAD는 판배열(dieline_id)에,
    # 박스 칼선 도면(cutline)은 박스 줄(dieline_box_id)에. layout_id는 예전 파일·올린 판 (참고)
    dieline_set_id: Mapped[int | None] = mapped_column(ForeignKey("dieline_set.id"), index=True)
    dieline_id: Mapped[int | None] = mapped_column(ForeignKey("dieline.id"), index=True)
    dieline_box_id: Mapped[int | None] = mapped_column(ForeignKey("dieline_box.id"), index=True)
    file_id: Mapped[int] = mapped_column(ForeignKey("file_object.id"))
    note: Mapped[str | None] = mapped_column(Text)
    replaced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    file: Mapped[FileObject] = relationship(lazy="joined")


# ---------------------------------------------------------------- 디자인 의뢰 (v1.4 3.8)


class DesignRequest(IdMixin, AuditMixin, VersionMixin, ActivityMixin, Base):
    """디자인 의뢰(제품)·목형 의뢰(판) (12/24 분리): 업체 1곳 + 대상 여러 개.
    의뢰 → 접수 → 작업 → 확정. 견적에서 요청하면 그 견적 1건에만 연결한다."""

    __tablename__ = "design_request"
    __table_args__ = (
        CheckConstraint(
            "status IN ('draft','submitted','accepted','working','confirmed','returned','stopped')",
            name="status",
        ),
        CheckConstraint("kind IN ('design','die')", name="kind"),
        # 견적 하나에 진행 중 의뢰는 종류마다 하나 (12/15, 두 번 눌러도 중복이 생기지 않게)
        Index(
            "uq_design_request_quote_active",
            "quote_id",
            "kind",
            unique=True,
            postgresql_where=text(
                "quote_id IS NOT NULL"
                " AND status IN ('draft','submitted','accepted','working','returned')"
            ),
        ),
    )

    code: Mapped[str] = mapped_column(Text, unique=True)  # 디자인 DR-날짜-일련, 목형 MR-날짜-일련
    # design 디자인 의뢰(디자인부, 대상 제품) / die 목형 의뢰(목형실, 대상 판)
    kind: Mapped[str] = mapped_column(Text, default="design", server_default="design")
    customer_id: Mapped[int] = mapped_column(ForeignKey("customer.id"), index=True)
    quote_id: Mapped[int | None] = mapped_column(ForeignKey("quote.id"), index=True)
    # 발주서 확정 때 만든 의뢰 (12/31, 4-1)
    order_id: Mapped[int | None] = mapped_column(
        ForeignKey("sales_order.id", use_alter=True, name="fk_design_request_order_id_sales_order"),
        index=True,
    )
    status: Mapped[str] = mapped_column(Text, default="draft")
    title: Mapped[str | None] = mapped_column(Text)
    due_date: Mapped[date | None] = mapped_column(Date)  # 희망 납기
    contact_name: Mapped[str | None] = mapped_column(Text)  # 고객 담당자
    # 영업이 요청한 디자인 담당자 (12/15). 접수하면 디자인 버전 담당이 된다
    designer_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))
    assignee_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # 작업
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # 확정
    return_reason: Mapped[str | None] = mapped_column(Text)
    note: Mapped[str | None] = mapped_column(Text)

    customer: Mapped[Customer] = relationship(lazy="joined")
    quote: Mapped[Quote | None] = relationship(lazy="joined")
    items: Mapped[list[DesignRequestItem]] = relationship(
        cascade="all, delete-orphan",
        order_by="[DesignRequestItem.seq, DesignRequestItem.id]",
        lazy="selectin",
    )


class DesignRequestItem(IdMixin, AuditMixin, Base):
    """의뢰 대상: 디자인 의뢰는 제품(item), 목형 의뢰는 판(layout) — 둘 중 하나 (12/24).
    사양은 품목·판에 있고, 여기에는 예상 수량·메모·확인한 사양 차수·목형 구분만 둔다.
    판 구성 요청값(독판·합판·조·시트)은 없앴다: 판은 영업이 견적·판 대장에서 정한다."""

    __tablename__ = "design_request_item"
    __table_args__ = (
        UniqueConstraint("request_id", "item_id"),
        UniqueConstraint("layout_id", "request_id"),  # 이름이 겹치지 않게 판 먼저
        UniqueConstraint("dieline_set_id", "request_id"),
        # 디자인 의뢰 = 제품, 칼선 의뢰 = 칼선 (예전 목형 의뢰는 판도 남아 있다, 12/29)
        CheckConstraint("(item_id IS NULL) <> (dieline_set_id IS NULL)", name="target"),
        CheckConstraint(
            "die_need IS NULL OR die_need IN ('new','reuse','modify')", name="die_need"
        ),
    )

    request_id: Mapped[int] = mapped_column(ForeignKey("design_request.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer, default=10)
    item_id: Mapped[int | None] = mapped_column(ForeignKey("item.id"), index=True)
    layout_id: Mapped[int | None] = mapped_column(ForeignKey("layout.id"), index=True)
    # 칼선 의뢰 대상 칼선 (12/29: 견적 하나 = 칼선 하나)
    dieline_set_id: Mapped[int | None] = mapped_column(ForeignKey("dieline_set.id"), index=True)
    quote_line_id: Mapped[int | None] = mapped_column(ForeignKey("quote_line.id"))
    # 목형 의뢰: 신규 제작 / 기존 목형 사용 / 수정
    die_need: Mapped[str | None] = mapped_column(Text)
    est_qty: Mapped[str | None] = mapped_column(Text)  # 예상 수량 (견적 수량 구간)
    ack_rev: Mapped[int] = mapped_column(Integer, default=0)  # 디자인부가 확인한 사양 차수
    note: Mapped[str | None] = mapped_column(Text)

    item: Mapped[Item | None] = relationship(foreign_keys=[item_id], lazy="joined")
    layout: Mapped[Layout | None] = relationship(foreign_keys=[layout_id], lazy="joined")
    dieline_set: Mapped[DielineSet | None] = relationship(
        foreign_keys=[dieline_set_id], lazy="joined"
    )


# ---------------------------------------------------------------- 발주서 (7·13.3)


class SalesOrder(IdMixin, AuditMixin, VersionMixin, ActivityMixin, Base):
    """발주서. 확정 = 1차 확정 (변경 검토 3.1): Job은 라인별 생산 확정(스케줄잡)에서 생긴다."""

    __tablename__ = "sales_order"
    __table_args__ = (
        CheckConstraint("status IN ('draft','confirmed','cancelled')", name="status"),
    )

    code: Mapped[str] = mapped_column(Text, unique=True)  # SO-날짜-일련 (미결 28)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customer.id"), index=True)
    quote_id: Mapped[int | None] = mapped_column(ForeignKey("quote.id"))
    order_date: Mapped[date] = mapped_column(Date)
    due_date: Mapped[date | None] = mapped_column(Date, index=True)
    status: Mapped[str] = mapped_column(Text, default="draft")
    # 고객 쪽 번호: 화면에서 관리하지 않음 (12/30). 데모 데이터 표시로만 씀
    customer_po: Mapped[str | None] = mapped_column(Text)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirmed_by: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))
    note: Mapped[str | None] = mapped_column(Text)

    customer: Mapped[Customer] = relationship(lazy="joined")
    quote: Mapped[Quote | None] = relationship(lazy="joined")
    lines: Mapped[list[SalesOrderLine]] = relationship(
        cascade="all, delete-orphan",
        order_by="[SalesOrderLine.seq, SalesOrderLine.id]",
        lazy="selectin",
    )


class OrderNote(IdMixin, AuditMixin, Base):
    """발주서 비고 (12/26): 제품을 넣을 때 판·제품의
    비고(기본 + 공정 비고)를 복사하고 발주서에서
    고친다.
    판 비고 = 발주서 + 판(layout_id), 제품 비고 = 발주서
    라인(order_line_id). process_code가 비면 기본
    비고이고, 복사할 때 기본 줄은 비어 있어도 만든다(복사했다는 표시)."""

    __tablename__ = "order_note"
    __table_args__ = (
        CheckConstraint("(layout_id IS NULL) <> (order_line_id IS NULL)", name="owner"),
    )

    order_id: Mapped[int] = mapped_column(ForeignKey("sales_order.id"), index=True)
    layout_id: Mapped[int | None] = mapped_column(ForeignKey("layout.id"))
    order_line_id: Mapped[int | None] = mapped_column(ForeignKey("sales_order_line.id"), index=True)
    process_code: Mapped[str | None] = mapped_column(ForeignKey("process.code"))
    text: Mapped[str] = mapped_column(Text, default="")

    process: Mapped[Process | None] = relationship(lazy="joined")


class SalesOrderLine(IdMixin, AuditMixin, Base):
    """발주서 라인 (7.2). 구성품 속지는 parent_line_id로 상위 라인에 붙는다 (13.3 ⑤).

    1차 확정 → 납기 최종 확정(due_confirmed_at, 담당 영업) → 생산 확정(released_at, 스케줄잡)
    (변경 검토 3.1·3.2). 구성품 라인은 상위 라인의 납기 확정을 따른다."""

    __tablename__ = "sales_order_line"
    __table_args__ = (
        CheckConstraint("demand_kind IN ('order','bom')", name="demand_kind"),
        CheckConstraint("supply IS NULL OR supply IN ('same_sheet','buy','make')", name="supply"),
        CheckConstraint("prep_billing IN ('separate','included','free')", name="prep_billing"),
        CheckConstraint(
            "status IN ('registered','confirmed','preparing','ready','producing',"
            "'produced','shipped','cancelled')",
            name="status",
        ),
    )

    order_id: Mapped[int] = mapped_column(ForeignKey("sales_order.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer, default=10)
    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"), index=True)
    demand_kind: Mapped[str] = mapped_column(Text, default="order")
    parent_line_id: Mapped[int | None] = mapped_column(ForeignKey("sales_order_line.id"))
    qty: Mapped[Decimal] = mapped_column(QTY)
    unit_price: Mapped[Decimal] = mapped_column(UNIT_PRICE, default=Decimal(0))
    amount: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    due_date: Mapped[date | None] = mapped_column(Date)
    layout_id: Mapped[int | None] = mapped_column(ForeignKey("layout.id"))
    design_id: Mapped[int | None] = mapped_column(ForeignKey("design.id"))
    supply: Mapped[str | None] = mapped_column(Text)  # 구성품 조달: 같은 판 / 구매 / 별도 생산
    # CTP 표시 (12/31): 처음 값은 켬. 판재·판비·재고는 같고 출력실이 보고 판단한다
    ctp: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    quote_tier_id: Mapped[int | None] = mapped_column(ForeignKey("quote_tier.id"))
    # 견적에서 온 줄 (12/31, 3a): 확정 견적의 안 박스. 수량·단가는 견적에서 고친다
    option_box_id: Mapped[int | None] = mapped_column(
        ForeignKey("quote_option_box.id", ondelete="SET NULL"), index=True
    )
    # 준비비 (12/24): 견적에서 넘어오거나 발주서 화면에서 넣는다. 별도 청구면 첫 출하 명세서에
    # 저절로.
    # 금액은 항목마다 prep_fees (12/26)
    prep_billing: Mapped[str] = mapped_column(Text, default="separate", server_default="separate")
    # 발주서할 때의 품목 사양 차수 (12/24): 재발주 때 사양이 바뀌었는지 본다
    spec_rev: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(Text, default="registered")
    on_hold: Mapped[bool] = mapped_column(Boolean, default=False)  # 발주서 후 디자인 변경 (7.8)
    hold_reason: Mapped[str | None] = mapped_column(Text)
    note: Mapped[str | None] = mapped_column(Text)
    due_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    due_confirmed_by: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))
    # 처음 확정한 납기 (12/21). 그 뒤 납기를 바꾸거나 다시 확정해도 그대로 (납기 준수율 기준)
    first_due_date: Mapped[date | None] = mapped_column(Date)
    # "납기 최종 확정 필요" 알림을 보낸 때 (디자인·목형이 모두 확정된 뒤 한 번)
    due_ready_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    release_run_id: Mapped[int | None] = mapped_column(ForeignKey("release_run.id"))
    # 생산 확정 미통과로 마지막에 알린 이유 (같은 이유면 다시 알리지 않는다, 6장 Q8)
    release_block: Mapped[str | None] = mapped_column(Text)
    # 분할 납품 (12/18): 영업은 체크하고 최종 납기 하나만. 생산 확정 때 작업지시를 바로 만들지 않고
    # 생산관리가 확인해 인쇄는 한 번, 후공정은 납품 요청(DeliveryCall)에 맞춰 Lot별로 진행한다
    split_delivery: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # 부족 마감 (12/18): 고객이 덜 받기로 해 출하한 수량으로 라인을 끝냄
    short_closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    short_close_reason: Mapped[str | None] = mapped_column(Text)

    item: Mapped[Item] = relationship(lazy="joined")
    layout: Mapped[Layout | None] = relationship(lazy="joined")
    design: Mapped[Design | None] = relationship(lazy="joined")
    prep_fees: Mapped[list[PrepFee]] = relationship(
        cascade="all, delete-orphan", order_by="PrepFee.seq", lazy="selectin"
    )


class PrepFee(IdMixin, Base):
    """준비비 한 항목 (12/26): 견적 줄 또는 발주서 줄에 항목(코드표 prep_kind)마다 금액 하나.

    디자인비·목형비·박·수지판비는 기준 단가로 저절로 채우고, 샘플비·교정비 등은 영업이 더한다."""

    __tablename__ = "prep_fee"
    __table_args__ = (
        CheckConstraint(
            "num_nonnulls(quote_line_id, order_line_id, option_box_id) = 1", name="one_line"
        ),
        UniqueConstraint("quote_line_id", "kind", name="uq_prep_fee_quote_kind"),
        UniqueConstraint("order_line_id", "kind", name="uq_prep_fee_order_kind"),
        UniqueConstraint("option_box_id", "kind", name="uq_prep_fee_option_kind"),
    )

    quote_line_id: Mapped[int | None] = mapped_column(
        ForeignKey("quote_line.id", ondelete="CASCADE"), index=True
    )
    order_line_id: Mapped[int | None] = mapped_column(
        ForeignKey("sales_order_line.id", ondelete="CASCADE"), index=True
    )
    # 견적 안 박스 (12/29 흐름 개편 2단계). 견적 줄(quote_line_id)은 2-3에서 없앤다
    option_box_id: Mapped[int | None] = mapped_column(
        ForeignKey("quote_option_box.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(Text)
    amount: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    seq: Mapped[int] = mapped_column(Integer, default=0)
    # 「기타」의 항목명 (12/31). 기타가 여럿이면 kind가 etc, etc2, etc3 …
    name: Mapped[str | None] = mapped_column(Text)

    def label(self, kinds: Mapping[str, str]) -> str:
        return self.name or kinds.get(self.kind.rstrip("0123456789"), self.kind)


DELIVERY_CALL_STATUSES = ("open", "planned", "cancelled")


class DeliveryCall(IdMixin, AuditMixin, Base):
    """분할 납품 요청 (12/18): 영업이 필요할 때 생산에 알린다 (예: 10,000개 중 2,000개 납품했고
    이번에 1,000개 말일까지). 생산관리가 후공정 Lot(하위 Job)을 만들면 planned."""

    __tablename__ = "delivery_call"
    __table_args__ = (CheckConstraint(f"status IN {DELIVERY_CALL_STATUSES}", name="status"),)

    order_line_id: Mapped[int] = mapped_column(ForeignKey("sales_order_line.id"), index=True)
    qty: Mapped[Decimal] = mapped_column(QTY)
    due_date: Mapped[date | None] = mapped_column(Date)
    note: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, default="open")
    job_id: Mapped[int | None] = mapped_column(ForeignKey("job.id"))  # 만든 후공정 Lot

    order_line: Mapped[SalesOrderLine] = relationship(lazy="joined")


class DesignReview(IdMixin, AuditMixin, Base):
    """디자인 검토 (변경 검토 3.5): 만들 수 있는지 사내에서 미리 확인한다 (고객 컨펌과 다름).
    견적 라인에서 요청하면 발주서로 전환할 때 발주서 라인에 이어진다. 다시 요청하면 새 줄,
    라인의 현재 검토 = 가장 최근 줄. 결과: 가능 / 조건부 가능 / 불가."""

    __tablename__ = "design_review"
    __table_args__ = (
        CheckConstraint("status IN ('requested','answered','cancelled')", name="status"),
        CheckConstraint("result IS NULL OR result IN ('ok','conditional','no')", name="result"),
    )

    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"), index=True)
    quote_line_id: Mapped[int | None] = mapped_column(ForeignKey("quote_line.id"), index=True)
    order_line_id: Mapped[int | None] = mapped_column(ForeignKey("sales_order_line.id"), index=True)
    request: Mapped[str] = mapped_column(Text)
    reply_by: Mapped[date | None] = mapped_column(Date)  # 회신 희망일
    requested_by: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))
    status: Mapped[str] = mapped_column(Text, default="requested")
    result: Mapped[str | None] = mapped_column(Text)
    opinion: Mapped[str | None] = mapped_column(Text)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    answered_by: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))

    item: Mapped[Item] = relationship(lazy="joined")


class SheetChange(IdMixin, AuditMixin, Base):
    """발주 변경 (변경 검토 3.6): 목형실 확정안이 이미 한 원지·원단 발주와 다를 때.
    열려 있으면 "발주 변경 처리 중" → 판 구성 확정을 막는다. 담당 영업이 처리를 마치면 풀린다."""

    __tablename__ = "sheet_change"
    __table_args__ = (CheckConstraint("status IN ('open','done','cancelled')", name="status"),)

    layout_id: Mapped[int] = mapped_column(ForeignKey("layout.id"), index=True)
    proposal: Mapped[str] = mapped_column(Text)  # 변경안: 규격·조 수 (목형실)
    status: Mapped[str] = mapped_column(Text, default="open")
    resolution: Mapped[str | None] = mapped_column(Text)  # 처리 내용 (영업)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_by: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))

    layout: Mapped[Layout] = relationship(lazy="joined")


class ChangeCost(IdMixin, AuditMixin, Base):
    """변경 비용 (변경 검토 3.6): 취소·재재단·재발주로 생긴 비용. 발주서에 연결만 하고
    발주서 금액·원가는 바꾸지 않는다. 고객 청구 / 영업비 / 손실 처리 중 하나."""

    __tablename__ = "change_cost"
    __table_args__ = (CheckConstraint("kind IN ('charge','sales','loss')", name="kind"),)

    order_id: Mapped[int] = mapped_column(ForeignKey("sales_order.id"), index=True)
    change_id: Mapped[int | None] = mapped_column(ForeignKey("sheet_change.id"), index=True)
    kind: Mapped[str] = mapped_column(Text)
    amount: Mapped[Decimal] = mapped_column(MONEY)
    occurred_on: Mapped[date] = mapped_column(Date, index=True)
    note: Mapped[str | None] = mapped_column(Text)


class ReleaseRun(IdMixin, AuditMixin, Base):
    """생산 확정 실행 기록 (변경 검토 3.2). 스케줄 실행은 slot(날짜 시:분)으로 두 번 돌지 않는다.
    results = [{order_id, order_code, lines, state(released/failed/waiting), reasons, jobs}]."""

    __tablename__ = "release_run"
    __table_args__ = (CheckConstraint("kind IN ('schedule','manual')", name="kind"),)

    kind: Mapped[str] = mapped_column(Text)
    slot: Mapped[str | None] = mapped_column(Text, unique=True)
    order_id: Mapped[int | None] = mapped_column(ForeignKey("sales_order.id"))  # 발주서 하나만
    ran_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ran_by: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))
    released: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    waiting: Mapped[int] = mapped_column(Integer, default=0)
    results: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)


__all__ = [
    "ChangeCost",
    "CipData",
    "DeliveryCall",
    "Design",
    "DesignProof",
    "DesignRequest",
    "DesignRequestItem",
    "DesignReview",
    "Quote",
    "QuoteLine",
    "QuoteTier",
    "QuoteVersion",
    "ReleaseRun",
    "SalesOrder",
    "SalesOrderLine",
    "SheetChange",
]


# 상태가 바뀌면 진행 기록에 저절로 한 줄 (12/15)
from app.domain.sales import rules as _rules  # noqa: E402

track_status("quote", _rules.QUOTE_STATUS)
track_status("design_request", _rules.REQUEST_STATUS)
track_status("sales_order", _rules.ORDER_STATUS)
track_status("sales_order_line", _rules.LINE_STATUS)  # 12/21: 문서 조회 이력용
