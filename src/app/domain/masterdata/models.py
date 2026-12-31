"""기준정보 테이블 (설계서 3·4·6·19장, 기준정보 분석 4장, 개발 계획 4.2).

- 코드는 화면용 유일 키, 테이블 간 연결은 내부 ID (설계서 1.4, 기준정보 분석 N1).
- 삭제하지 않고 is_active(사용 여부)로 끈다. 코드는 재사용하지 않는다 (N4).
- 코드 체계·작성 기준은 확정 전(미결 27, 판정 회의)이라 칸은 넉넉히, 검사는 서비스에서 한다.
"""

from datetime import date, datetime
from decimal import Decimal
from typing import Any, overload

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    Text,
    UniqueConstraint,
    event,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, object_session, relationship

from app.core.activity import track_status
from app.core.auth.models import AppUser
from app.core.db import AuditMixin, Base, IdMixin, VersionMixin
from app.domain.masterdata.sheet_size import (
    LINER_PAIR,
    NO_SIZE,
    LinerSizeMixin,
    SheetSize,
    SheetSizeMixin,
    sizes_text,
)

QTY = Numeric(14, 3)
BOM_QTY = Numeric(14, 4)  # 상위 1단위당 수량 (구성품 개수, 판 1장당 판재 …)
MONEY = Numeric(14, 0)
UNIT_PRICE = Numeric(14, 4)
RATE = Numeric(9, 6)
AREA = Numeric(12, 6)  # ㎡


# ---------------------------------------------------------------- 코드표


MM = Numeric(10, 2)  # 박스 규격·칼사이즈 (mm, 소수 2자리)


class CodeValue(AuditMixin, Base):
    """코드표 (지종·골종류·지종배합·지기구조·부자재/부속품 분류·금형 구분 …, 기준정보 분석 N18).

    값 추가는 해당 마스터 작성 부서가 요청하고 PM이 등록한다 (4.8).
    """

    __tablename__ = "code_value"

    type: Mapped[str] = mapped_column(Text, primary_key=True)
    code: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[str | None] = mapped_column(Text)


# ---------------------------------------------------------------- 거래처·협력사


class Customer(IdMixin, AuditMixin, Base):
    __tablename__ = "customer"
    __table_args__ = (
        CheckConstraint("tax_type IN ('taxable','zero','exempt')", name="tax_type"),
        CheckConstraint("closing_day IN ('25','end')", name="closing_day"),
    )

    code: Mapped[str] = mapped_column(Text, unique=True)  # 숫자 4자리 (미결 3, N15)
    name: Mapped[str] = mapped_column(Text)
    biz_no: Mapped[str | None] = mapped_column(Text)
    phone: Mapped[str | None] = mapped_column(Text)
    address: Mapped[str | None] = mapped_column(Text)
    legacy_code: Mapped[str | None] = mapped_column(Text, index=True)  # 현행 고객번호 (N15)
    # 거래 조건 (12/14): 세금형태(과세·영세·면세), 세금계산서 발행일, 결제조건
    # 담당·납품 주소·계좌·관리 담당은 여러 개라 아래 customer_* 표에 둔다 (12/21 기준정보 회의)
    tax_type: Mapped[str] = mapped_column(Text, default="taxable", server_default="taxable")
    tax_issue: Mapped[str | None] = mapped_column(Text)  # 예: 월말, 납품 시, 매월 15일
    payment_terms: Mapped[str | None] = mapped_column(Text)  # 예: 익월 말 현금, 60일 어음
    closing_day: Mapped[str | None] = mapped_column(Text)  # 마감일: 25일 / 말일 (12/21)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[str | None] = mapped_column(Text)


class CustomerContact(IdMixin, AuditMixin, Base):
    """고객 담당 정보 (12/21). 한 고객에 여러 명, 먼저 등록한 사람이 기본."""

    __tablename__ = "customer_contact"

    customer_id: Mapped[int] = mapped_column(ForeignKey("customer.id"), index=True)
    name: Mapped[str] = mapped_column(Text)
    duty: Mapped[str | None] = mapped_column(Text)  # 업무 (예: 발주, 정산, 디자인)
    phone: Mapped[str | None] = mapped_column(Text)
    email: Mapped[str | None] = mapped_column(Text)
    note: Mapped[str | None] = mapped_column(Text)

    customer: Mapped[Customer] = relationship()


class CustomerAddress(IdMixin, AuditMixin, Base):
    """고객 납품 주소와 입고 조건 (12/21). 먼저 등록한 주소가 출하 납품처 기본값."""

    __tablename__ = "customer_address"
    __table_args__ = (CheckConstraint("forklift IN ('yes','no')", name="forklift"),)

    customer_id: Mapped[int] = mapped_column(ForeignKey("customer.id"), index=True)
    kind: Mapped[str | None] = mapped_column(Text)  # 구분 (예: 본사, 1공장, 물류센터)
    address: Mapped[str] = mapped_column(Text)
    contact_name: Mapped[str | None] = mapped_column(Text)
    phone: Mapped[str | None] = mapped_column(Text)
    forklift: Mapped[str | None] = mapped_column(Text)  # yes / no, 비우면 아직 모름
    max_truck_ton: Mapped[Decimal | None] = mapped_column(Numeric(5, 1))
    lunch_start: Mapped[str | None] = mapped_column(Text)  # 시각은 "HH:MM"
    lunch_end: Mapped[str | None] = mapped_column(Text)
    receive_start: Mapped[str | None] = mapped_column(Text)
    receive_end: Mapped[str | None] = mapped_column(Text)
    note: Mapped[str | None] = mapped_column(Text)

    customer: Mapped[Customer] = relationship()

    @property
    def contact(self) -> str:
        return " ".join(x for x in (self.contact_name, self.phone) if x)

    @property
    def conditions(self) -> str:
        """입고 조건 한 줄: 지게차 있음 · 최대 5톤 · 점심 12:00~13:00 · 입고 09:00~17:00."""
        out: list[str] = []
        if self.forklift:
            out.append("지게차 있음" if self.forklift == "yes" else "지게차 없음")
        if self.max_truck_ton is not None:
            out.append(f"최대 {self.max_truck_ton.normalize():f}톤")
        for label, a, b in (
            ("점심", self.lunch_start, self.lunch_end),
            ("입고", self.receive_start, self.receive_end),
        ):
            if a or b:
                out.append(f"{label} {a or ''}~{b or ''}")
        if self.note:
            out.append(self.note)
        return " · ".join(out)


class CustomerAccount(IdMixin, AuditMixin, Base):
    """고객 계좌 정보 (12/21)."""

    __tablename__ = "customer_account"

    customer_id: Mapped[int] = mapped_column(ForeignKey("customer.id"), index=True)
    bank: Mapped[str] = mapped_column(Text)
    account_no: Mapped[str] = mapped_column(Text)
    holder: Mapped[str | None] = mapped_column(Text)  # 예금주
    note: Mapped[str | None] = mapped_column(Text)

    customer: Mapped[Customer] = relationship()


class CustomerManager(IdMixin, AuditMixin, Base):
    """고객을 관리하는 사내 담당 (12/21). ERP 아이디에서 고른다."""

    __tablename__ = "customer_manager"
    __table_args__ = (UniqueConstraint("customer_id", "user_id"),)

    customer_id: Mapped[int] = mapped_column(ForeignKey("customer.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("app_user.id"), index=True)

    customer: Mapped[Customer] = relationship()
    user: Mapped[AppUser] = relationship(foreign_keys=[user_id])


class Partner(IdMixin, AuditMixin, Base):
    """협력사: 공급사·외주사·겸업 (설계서 17.2, N16, J43). 디자인 = 고객 디자인팀
    (변경 검토 3.7): 연결한 고객의 디자인만 포털에서 등록·컨펌한다."""

    __tablename__ = "partner"
    __table_args__ = (
        CheckConstraint("kind IN ('supply','outsource','both','design')", name="kind"),
        CheckConstraint("kind <> 'design' OR customer_id IS NOT NULL", name="design_customer"),
    )

    code: Mapped[str] = mapped_column(Text, unique=True)  # V + 일련(4)
    name: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    biz_no: Mapped[str | None] = mapped_column(Text)
    phone: Mapped[str | None] = mapped_column(Text)
    address: Mapped[str | None] = mapped_column(Text)
    contact_name: Mapped[str | None] = mapped_column(Text)
    portal_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False
    )  # 포털 직접 사용 / 대리 입력
    legacy_code: Mapped[str | None] = mapped_column(Text, index=True)
    # 디자인 구분만: 이 디자인팀이 일하는 고객 (그 고객 건만 보인다)
    customer_id: Mapped[int | None] = mapped_column(ForeignKey("customer.id"), index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[str | None] = mapped_column(Text)


# ---------------------------------------------------------------- 공정


class Process(AuditMixin, Base):
    """11대 표준 공정 (설계서 2.2). 공정코드는 식별자이며 순서가 아니다."""

    __tablename__ = "process"

    code: Mapped[str] = mapped_column(Text, primary_key=True)  # OP00 ~ OP10
    name: Mapped[str] = mapped_column(Text)
    unit_code: Mapped[str] = mapped_column(ForeignKey("unit.code"))  # 관리 단위
    uses_sheet: Mapped[bool] = mapped_column(Boolean, default=True)  # 시트 로스 계산 대상
    is_split_point: Mapped[bool] = mapped_column(Boolean, default=False)
    after_split: Mapped[bool] = mapped_column(Boolean, default=False)  # 개체(EA) 단위 공정
    outsourcable: Mapped[bool] = mapped_column(Boolean, default=True)
    inhouse_capable: Mapped[bool] = mapped_column(Boolean, default=True)
    requires_detail: Mapped[bool] = mapped_column(Boolean, default=False)  # OP02·OP03
    # 근무조 (12/16): 공정마다 다르면 넣는다. 비우면 운영 설정 기본값 (주간 09:00·야간 20:00·8시간)
    day_start: Mapped[str | None] = mapped_column(Text)  # "09:00"
    night_start: Mapped[str | None] = mapped_column(Text)  # "20:00"
    shift_hours: Mapped[int | None] = mapped_column(Integer)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[str | None] = mapped_column(Text)


class ProcessDetail(IdMixin, AuditMixin, Base):
    """세부 공정 (코팅·후가공 종류, 미결 29).
    기본 (12/18): 공정마다 하나. 세부 공정을 비운 줄은 이것으로 본다 (예: 접착 → 단면접착)."""

    __tablename__ = "process_detail"
    __table_args__ = (UniqueConstraint("process_code", "code"),)

    process_code: Mapped[str] = mapped_column(ForeignKey("process.code"))
    code: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class ProcessMaterial(IdMixin, AuditMixin, Base):
    """공정 단위당 소모 자재 = Job 자재 (설계서 4.2). 예: OP00 CTP 판 1장당 CTP 판재 1장.
    세부 공정을 지정하면 그 세부 공정일 때만 쓴다 (12/31: 판형 → 사용 판재)."""

    __tablename__ = "process_material"
    __table_args__ = (UniqueConstraint("process_code", "process_detail_id", "item_id"),)

    process_code: Mapped[str] = mapped_column(ForeignKey("process.code"))
    process_detail_id: Mapped[int | None] = mapped_column(ForeignKey("process_detail.id"))
    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"))
    qty_per_unit: Mapped[Decimal] = mapped_column(BOM_QTY)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    note: Mapped[str | None] = mapped_column(Text)


class RoutingTemplate(AuditMixin, Base):
    """표준 라우팅 (설계서 2.3). 품목 라우팅은 여기서 시작해 차이만 고친다 (J36)."""

    __tablename__ = "routing_template"

    code: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    steps: Mapped[str] = mapped_column(Text)  # "OP00>OP01>OP02>OP03>OP05>OP06>OP07>OP08"
    # 생산 타입별 기본 템플릿 (v1.4 3.1). 사양에서 라우팅을 만들 때 이 타입의 템플릿을 쓴다
    production_type: Mapped[str | None] = mapped_column(Text, unique=True)
    # 기본 외주 공정: "OP01" 또는 "OP09:V0004" (공정[:외주처 코드]), 쉼표로 여러 개
    outsourced_steps: Mapped[str | None] = mapped_column(Text)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[str | None] = mapped_column(Text)


# ---------------------------------------------------------------- 창고·설비


class Warehouse(IdMixin, AuditMixin, Base):
    __tablename__ = "warehouse"
    __table_args__ = (CheckConstraint("kind IN ('internal','partner')", name="kind"),)

    code: Mapped[str] = mapped_column(Text, unique=True)
    name: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)  # 사내 / 외주처 (사급·보관 자산 위치)
    partner_id: Mapped[int | None] = mapped_column(ForeignKey("partner.id"))
    # 공정 완료 재고 창고: 그 공정에서 끝난 완제품이 먼저 쌓이는 곳 (출하팀이 필요할 때 옮긴다)
    process_code: Mapped[str | None] = mapped_column(ForeignKey("process.code"), index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[str | None] = mapped_column(Text)


PALLET_MATERIALS = {"wood": "목재", "plastic": "플라스틱", "paper": "종이", "steel": "철재"}


class PalletType(IdMixin, AuditMixin, Base):
    """파렛트 종류 (12/23): 마지막 공정 포장 정보에서 고르고,
    종류별로 입고·포장 사용·출고 수량을 관리한다."""

    __tablename__ = "pallet_type"
    __table_args__ = (
        CheckConstraint(
            "material IS NULL OR material IN ('wood','plastic','paper','steel')", name="material"
        ),
    )

    code: Mapped[str] = mapped_column(Text, unique=True)
    name: Mapped[str] = mapped_column(Text)
    kind: Mapped[str | None] = mapped_column(Text)  # 종류 (예: KCC, KPP, 자사, 일회용)
    material: Mapped[str | None] = mapped_column(Text)
    length: Mapped[int | None] = mapped_column(Integer)  # 규격 장 (mm)
    width: Mapped[int | None] = mapped_column(Integer)  # 규격 폭 (mm)
    height: Mapped[int | None] = mapped_column(Integer)  # 파렛트 높이 (mm)
    # 회수 대상 (12/23): 임대 파렛트(KCC·KPP 등)는 고객에게서 돌려받는다 → 출하 건별 회수 관리
    returnable: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[str | None] = mapped_column(Text)

    @property
    def size_text(self) -> str:
        dims = [d for d in (self.length, self.width, self.height) if d]
        return "×".join(f"{d:,}" for d in dims)

    @property
    def label(self) -> str:
        return " ".join(x for x in (self.name, self.size_text and f"({self.size_text})") if x)


class Location(IdMixin, AuditMixin, Base):
    """창고 안 위치 (예: 목형창고 A01, A02). 원자재·완제품 Lot과 목형·금형 등 자산을 둔다.
    full_code = 창고코드-위치코드 (전체에서 유일, 화면·엑셀에서 위치를 고르는 키)."""

    __tablename__ = "location"
    __table_args__ = (UniqueConstraint("warehouse_id", "code"),)

    warehouse_id: Mapped[int] = mapped_column(ForeignKey("warehouse.id"))
    code: Mapped[str] = mapped_column(Text)
    full_code: Mapped[str] = mapped_column(Text, unique=True)
    name: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    warehouse: Mapped[Warehouse] = relationship(lazy="joined")

    @property
    def label(self) -> str:
        """화면 표시: 목형창고 A01 (선반 1)."""
        return f"{self.warehouse.name} {self.code}" + (f" ({self.name})" if self.name else "")


@event.listens_for(Location, "before_insert")
@event.listens_for(Location, "before_update")
def _location_full_code(mapper: Any, conn: Any, target: Location) -> None:
    wh = conn.scalar(select(Warehouse.code).where(Warehouse.id == target.warehouse_id))
    target.full_code = f"{wh}-{target.code}"


EQUIPMENT_STATUS = {"running": "가동", "maintenance": "점검·수리 중", "broken": "고장"}
EQUIPMENT_LOG_KIND = {
    "inspection": "정기 점검",
    "repair": "수리",
    "parts": "부품 교체",
    "breakdown": "고장",
    "other": "기타",
}


class Equipment(IdMixin, AuditMixin, Base):
    """인쇄기·설비 대장 (미팅 자료 옵션 B, 12/14 설비 정보·관리 추가).
    상태는 점검·수리 이력을 넣을 때 바뀐다. 폐기·매각은 '사용 안 함'.

    번호는 목형과 같은 기준 (12/17): code = 설비 ID (구분 2 + 일련 6, 자동, 바뀌지 않음).
    mgmt_no = 관리번호 (설치 위치를 옮기면 바뀔 수 있음, 사용 중인 같은 구분끼리 유일).
    바뀐 관리번호·설치 위치는 equipment_number_log에 남는다."""

    __tablename__ = "equipment"
    __table_args__ = (
        CheckConstraint("status IN ('running','maintenance','broken')", name="status"),
        CheckConstraint("press IS NULL OR press IN ('dg','hl')", name="press"),
        Index(
            "uq_equipment_mgmt_no_in_use",
            "kind",
            "mgmt_no",
            unique=True,
            postgresql_where=text("is_active AND mgmt_no IS NOT NULL"),
        ),
    )

    code: Mapped[str] = mapped_column(Text, unique=True)
    kind: Mapped[str] = mapped_column(Text, default="ET", server_default="ET")  # 설비 구분
    mgmt_no: Mapped[str | None] = mapped_column(Text, index=True)  # 관리번호
    name: Mapped[str] = mapped_column(Text)
    process_code: Mapped[str | None] = mapped_column(ForeignKey("process.code"))
    model: Mapped[str | None] = mapped_column(Text)
    maker: Mapped[str | None] = mapped_column(Text)  # 제조사
    serial_no: Mapped[str | None] = mapped_column(Text)  # 제조번호
    location_id: Mapped[int | None] = mapped_column(ForeignKey("location.id"))  # 설치 위치
    manager: Mapped[str | None] = mapped_column(Text)  # 담당자
    status: Mapped[str] = mapped_column(Text, default="running", server_default="running")
    inspection_cycle_days: Mapped[int | None] = mapped_column(Integer)  # 정기 점검 주기 (일)
    next_inspection_on: Mapped[date | None] = mapped_column(Date)  # 다음 점검일
    press: Mapped[str | None] = mapped_column(Text)  # 판형 (12/31): dg 대국전 / hl 하드롱
    max_sheet_length: Mapped[int | None] = mapped_column(Integer)  # mm
    max_sheet_width: Mapped[int | None] = mapped_column(Integer)
    min_sheet_length: Mapped[int | None] = mapped_column(Integer)  # 설계서 23.1-9 최소 시트
    min_sheet_width: Mapped[int | None] = mapped_column(Integer)
    plate_length: Mapped[int | None] = mapped_column(Integer)  # 기계별 판 규격 (미결 9)
    plate_width: Mapped[int | None] = mapped_column(Integer)
    max_colors: Mapped[int | None] = mapped_column(Integer)
    sheets_per_hour: Mapped[int | None] = mapped_column(Integer)  # 인쇄 속도 (예상 작업 시간)
    installed_on: Mapped[date | None] = mapped_column(Date)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[str | None] = mapped_column(Text)

    location: Mapped[Location | None] = relationship(lazy="joined")

    @property
    def label(self) -> str:
        """화면 표시 (12/18): 관리번호 + 설비 이름 (PR-01 1호기). 설비 ID는 상세에서."""
        return f"{self.mgmt_no} {self.name}" if self.mgmt_no else self.name


class EquipmentNumberLog(IdMixin, AuditMixin, Base):
    """설비 관리번호·설치 위치 변경 이력 (12/17, 목형과 같은 기준). 예전 관리번호로도 찾게."""

    __tablename__ = "equipment_number_log"

    equipment_id: Mapped[int] = mapped_column(ForeignKey("equipment.id"), index=True)
    mgmt_no: Mapped[str | None] = mapped_column(Text, index=True)  # 바뀌기 전 관리번호
    location_id: Mapped[int | None] = mapped_column(ForeignKey("location.id"))  # 바뀌기 전 위치
    reason: Mapped[str | None] = mapped_column(Text)

    location: Mapped[Location | None] = relationship(lazy="joined")


class EquipmentLog(IdMixin, AuditMixin, Base):
    """설비 점검·수리 이력. 넣을 때 설비 상태(status_after)와 다음 점검일을 바꾼다."""

    __tablename__ = "equipment_log"
    __table_args__ = (
        CheckConstraint("kind IN ('inspection','repair','parts','breakdown','other')", name="kind"),
        CheckConstraint("status_after IN ('running','maintenance','broken')", name="status_after"),
    )

    equipment_id: Mapped[int] = mapped_column(ForeignKey("equipment.id"), index=True)
    occurred_on: Mapped[date] = mapped_column(Date, index=True)
    kind: Mapped[str] = mapped_column(Text)
    content: Mapped[str] = mapped_column(Text)
    cost: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    partner_id: Mapped[int | None] = mapped_column(ForeignKey("partner.id"))  # 수리 업체
    downtime_hours: Mapped[Decimal | None] = mapped_column(Numeric(8, 1))  # 멈춘 시간
    status_after: Mapped[str] = mapped_column(Text)

    partner: Mapped[Partner | None] = relationship(lazy="joined")


# ---------------------------------------------------------------- 품목


class PlateField[T]:
    """품목의 판 사양 칸 (12/24 판 먼저 구조): 값은 기준 판(Layout)에 있고 품목은 그 값을 읽고 쓴다.

    같은 판을 기준 판으로 쓰는 제품은 판 사양을 함께 쓴다 (한 제품에서 고치면 같이 바뀐다).
    기준 판이 없는 품목(원지·원단·부자재·부속품·구매 제품)은 비어 있고, 값을 넣으면 막는다."""

    def __init__(self, default: Any = None) -> None:
        self.default = default
        self.name = ""

    def __set_name__(self, owner: type, name: str) -> None:
        self.name = name

    @overload
    def __get__(self, obj: None, owner: type) -> PlateField[T]: ...
    @overload
    def __get__(self, obj: Item, owner: type) -> T: ...
    def __get__(self, obj: Item | None, owner: type) -> PlateField[T] | T:
        if obj is None:
            return self
        lay = obj.plate
        return self.default if lay is None else getattr(lay, self.name)

    def __set__(self, obj: Item, value: T) -> None:
        lay = obj.plate
        if lay is None:
            if value in (None, "", self.default):
                return
            raise ValueError(f"{obj.code}: 기준 판이 없어 판 사양({self.name})을 넣을 수 없어요")
        setattr(lay, self.name, value)


# 품목에서 읽고 쓰는 판 사양 칸 (품목 쪽 이름, 값은 Layout에 있다)
PLATE_FIELDS = (
    "production_type",
    "sabari",
    "base_sheet_item_id",
    "base_liner_item_id",
    "sheet_length",
    "sheet_width",
    "liner_length",
    "liner_width",
    "print_method",
    "front_colors",
    "front_spot",
    "back_colors",
    "back_spot",
    "coating",
    "finishes",
    "resin_plate_supply",
    "blank_length",
    "blank_width",
    "blank_confirmed_at",
    "blank_confirmed_by",
    "print_confirmed_at",
    "print_confirmed_by",
    "print_requested",
    "print_confirm_reason",
)
# 품목 쪽 이름 → 판 칸 이름 (같으면 적지 않는다)
PLATE_ALIASES = {"base_sheet_item_id": "sheet_item_id", "base_liner_item_id": "liner_item_id"}


def plate_attr(field: str) -> str:
    """품목의 판 사양 칸 이름 → 판(Layout)의 칸 이름."""
    return PLATE_ALIASES.get(field, field)


class _AliasField[T](PlateField[T]):
    def __init__(self, target: str) -> None:
        super().__init__()
        self.target = target

    def __set_name__(self, owner: type, name: str) -> None:
        self.name = self.target


class Item(IdMixin, AuditMixin, VersionMixin, Base):
    """품목 (설계서 3.1·3.4). 분류별 칸이 달라 분류에 없는 칸은 비워 둔다.

    판 먼저 구조 (12/24): 완제품·구성품의 원지·원단·규격·칼사이즈·인쇄·코팅·후가공 공정·확정은
    기준 판(base_layout)에 있다 (PlateField). 품목에는 박스 규격·결속·구성품·분할 뒤 공정·디자인이
    남는다."""

    __tablename__ = "item"
    __table_args__ = (
        CheckConstraint("category IN ('P','S','R','A','I','F')", name="category"),
        CheckConstraint("status IN ('quote','draft','confirmed')", name="status"),
        CheckConstraint(
            "procurement IS NULL OR procurement IN ('buy','make','mixed')", name="procurement"
        ),
        CheckConstraint(
            "board_supply IS NULL OR board_supply IN ('partner','company')", name="board_supply"
        ),
    )

    code: Mapped[str] = mapped_column(Text, unique=True)
    category: Mapped[str] = mapped_column(Text, index=True)
    name: Mapped[str] = mapped_column(Text)
    base_unit: Mapped[str] = mapped_column(ForeignKey("unit.code"))
    customer_id: Mapped[int | None] = mapped_column(ForeignKey("customer.id"), index=True)

    # 채번에 쓴 일련·리비전 (리비전을 올리면 같은 일련, 리비전 +1)
    serial: Mapped[int | None] = mapped_column(Integer)
    revision: Mapped[int] = mapped_column(Integer, default=0)
    revision_of_id: Mapped[int | None] = mapped_column(ForeignKey("item.id"))

    # 화면에는 보이지 않는 단계 (12/21 [확인] 없앰): quote 견적품(임시 코드, 3.9) / draft 등록 /
    # confirmed 발주서 1차 확정에 쓴 품목 (제품명은 권한자만 변경). 화면의 상태는 is_active.
    # 미완 = 빈 필수 칸 (J4·J25)
    status: Mapped[str] = mapped_column(Text, default="draft")
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirmed_by: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))
    is_incomplete: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    missing_fields: Mapped[str | None] = mapped_column(Text)  # "장, 폭, 결속단위"

    # 사양 차수 (설계 v1.4 3.2): 완제품·구성품 사양이 바뀔 때마다 +1, 스냅샷은 spec_revision
    spec_rev: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    last_order_date: Mapped[date | None] = mapped_column(Date)  # J27
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[str | None] = mapped_column(Text)

    # 원지(P)·원단(S)
    paper_type: Mapped[str | None] = mapped_column(Text)  # 지종 (code_value paper_type)
    gsm: Mapped[int | None] = mapped_column(Integer)  # 평량
    flute: Mapped[str | None] = mapped_column(Text)  # 골종류
    mix: Mapped[str | None] = mapped_column(Text)  # 지종배합

    # 부자재(R)·부속품(A)
    sub_category: Mapped[str | None] = mapped_column(Text)

    # 완제품(F)·구성품(I)
    board_spec: Mapped[str | None] = mapped_column(Text)  # 싸바리 보드 사양 (두께·재질·규격)
    board_supply: Mapped[str | None] = mapped_column(Text)  # 싸바리 보드 조달: 외주사 / 사급
    # 후가공 디자인 정보 (12/24): 박 종류·위치·면적 등. 후가공 공정은 판에, 이 정보는 제품에
    finish_design: Mapped[str | None] = mapped_column(Text)
    procurement: Mapped[str | None] = mapped_column(Text)  # F: 생산/구매, I: 구매/제조/혼용
    sellable: Mapped[bool] = mapped_column(Boolean, default=False)
    # 박스 규격·칼사이즈 mm, 소수 2자리까지 (12/14)
    length: Mapped[Decimal | None] = mapped_column(MM)  # 박스 규격 장 mm (미결 26 종결)
    width: Mapped[Decimal | None] = mapped_column(MM)
    height: Mapped[Decimal | None] = mapped_column(MM)
    # 견적 박스 정보 (12/29 흐름 개편 2단계): 박스 유형(코드표 box_type). 특이사항은 비고(note).
    # 원지·원단 고르기는 견적 박스(quote_box)에 (12/30)
    box_type: Mapped[str | None] = mapped_column(Text)
    # 포장단위 (12/25 결속단위 → 포장단위): 박스당 개수 · 파렛트당 박스 수 · 기준 파렛트
    bundle_qty: Mapped[int | None] = mapped_column(Integer)  # 박스당 개수 (EA)
    pallet_bundles: Mapped[int | None] = mapped_column(Integer)  # 파렛트당 박스 수
    base_pallet_id: Mapped[int | None] = mapped_column(ForeignKey("pallet_type.id"))
    base_layout_id: Mapped[int | None] = mapped_column(
        ForeignKey("layout.id", use_alter=True, name="fk_item_base_layout_id_layout")
    )

    customer: Mapped[Customer | None] = relationship(lazy="joined")

    # ------------------------------------------------ 판 사양 (기준 판에 있다, 12/24)
    production_type: PlateField[str | None] = PlateField()
    sabari: PlateField[bool] = PlateField(False)
    base_sheet_item_id: PlateField[int | None] = _AliasField("sheet_item_id")
    base_liner_item_id: PlateField[int | None] = _AliasField("liner_item_id")
    sheet_length: PlateField[int | None] = PlateField()
    sheet_width: PlateField[int | None] = PlateField()
    liner_length: PlateField[int | None] = PlateField()
    liner_width: PlateField[int | None] = PlateField()
    print_method: PlateField[str | None] = PlateField()
    front_colors: PlateField[int | None] = PlateField()
    front_spot: PlateField[int | None] = PlateField()
    back_colors: PlateField[int | None] = PlateField()
    back_spot: PlateField[int | None] = PlateField()
    coating: PlateField[str | None] = PlateField()
    finishes: PlateField[str | None] = PlateField()
    resin_plate_supply: PlateField[str | None] = PlateField()
    blank_length: PlateField[Decimal | None] = PlateField()
    blank_width: PlateField[Decimal | None] = PlateField()
    blank_confirmed_at: PlateField[datetime | None] = PlateField()
    blank_confirmed_by: PlateField[int | None] = PlateField()
    print_confirmed_at: PlateField[datetime | None] = PlateField()
    print_confirmed_by: PlateField[int | None] = PlateField()
    print_requested: PlateField[dict[str, Any] | None] = PlateField()
    print_confirm_reason: PlateField[str | None] = PlateField()

    @property
    def plate(self) -> Layout | None:
        """기준 판 (판 사양). 완제품·구성품(생산)만 있다."""
        if not self.base_layout_id:
            return None
        s = object_session(self)
        return s.get(Layout, self.base_layout_id) if s is not None else None

    @property
    def size(self) -> SheetSize:
        """완제품·구성품의 기준 시트 규격 (원지, 원단만이면 원단). 합지 원단은 liner_size."""
        return SheetSize(self.sheet_length, self.sheet_width)

    @property
    def liner_size(self) -> SheetSize:
        return SheetSize(self.liner_length, self.liner_width)

    # 화면의 원지·원단 선택 (12/14): 저장은 원지·원단 조합 + 기준 원지·원단 / 합지 원단 칸
    @property
    def paper_item_id(self) -> int | None:
        """원지 (원지만·원지+원단이면 기준 원지 칸)."""
        if self.production_type in ("paper", "paper_board"):
            return self.base_sheet_item_id
        return None

    @property
    def board_item_id(self) -> int | None:
        """원단 (원단만이면 기준 칸, 원지+원단이면 합지 원단 칸)."""
        if self.production_type == "board":
            return self.base_sheet_item_id
        if self.production_type == "paper_board":
            return self.base_liner_item_id
        return None

    # 화면의 원지 규격·원단 규격 (12/20): 원지가 있으면 sheet_* = 원지, liner_* = 원단.
    # 원단만이면 sheet_* = 원단. 합지하는 원지와 원단의 규격은 달라도 된다
    @property
    def paper_size(self) -> SheetSize:
        return self.size if self.paper_item_id else NO_SIZE

    @property
    def board_size(self) -> SheetSize:
        if not self.board_item_id:
            return NO_SIZE
        return self.liner_size if self.paper_item_id else self.size

    @property
    def paper_length(self) -> int | None:
        return self.paper_size.length

    @property
    def paper_width(self) -> int | None:
        return self.paper_size.width

    @property
    def board_length(self) -> int | None:
        return self.board_size.length

    @property
    def board_width(self) -> int | None:
        return self.board_size.width

    @property
    def size_label(self) -> str:
        """기준 시트 규격(sheet_*)의 화면 이름: 원단만이면 원단 규격."""
        return "원단 규격" if self.production_type == "board" else "원지 규격"

    @property
    def size_text(self) -> str:
        """박스 규격 장×폭×고 (mm). 넣은 칸만."""
        dims = [d for d in (self.length, self.width, self.height) if d]
        return "×".join(f"{d.normalize():f}" if hasattr(d, "normalize") else str(d) for d in dims)


class SpecRevision(IdMixin, AuditMixin, Base):
    """제품 사양 차수 (설계 v1.4 3.2). 견적·디자인 의뢰가 같은 이력을 본다.

    snapshot = 그 차수의 사양 전체, changes = {칸: [이전,이후]} (1차는 빈 dict).
    """

    __tablename__ = "spec_revision"
    __table_args__ = (
        UniqueConstraint("item_id", "rev_no"),
        CheckConstraint(
            "reason_kind IS NULL OR reason_kind IN ('customer','internal','design')",
            name="reason_kind",
        ),
    )

    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"), index=True)
    rev_no: Mapped[int] = mapped_column(Integer)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    changes: Mapped[dict[str, Any]] = mapped_column(JSONB)
    reason: Mapped[str | None] = mapped_column(Text)
    reason_kind: Mapped[str | None] = mapped_column(Text)  # 고객 요청 / 내부 검토 / 디자인부


class ItemUnitConversion(IdMixin, AuditMixin, Base):
    """품목별 환산 (1속 = 50EA, 1연 = 500매 …). 품목 무관 환산은 core unit_conversion."""

    __tablename__ = "item_unit_conversion"
    __table_args__ = (UniqueConstraint("item_id", "from_unit", "to_unit"),)

    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"))
    from_unit: Mapped[str] = mapped_column(ForeignKey("unit.code"))
    to_unit: Mapped[str] = mapped_column(ForeignKey("unit.code"))
    factor: Mapped[Decimal] = mapped_column(Numeric(18, 6))


class ProductComponent(IdMixin, AuditMixin, Base):
    """제품 구성품 (v1.4 3.3). BOM 대신 한 단계 목록: 속지·인서트(I), 패드 등 부속품(A).

    시트 자재는 품목의 기준 원지·원단에서, 공정 원료(잉크·접착제)는 공정 원료비로 계산한다.
    """

    __tablename__ = "product_component"
    __table_args__ = (
        UniqueConstraint("parent_item_id", "child_item_id"),
        CheckConstraint("supply IN ('same_sheet','make','buy')", name="supply"),
        CheckConstraint("parent_item_id <> child_item_id", name="not_self"),
        CheckConstraint("packing IN ('input','separate')", name="packing"),
        CheckConstraint(
            "(packing = 'input') = (input_process_code IS NOT NULL)", name="packing_process"
        ),
    )

    parent_item_id: Mapped[int] = mapped_column(ForeignKey("item.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer, default=10)
    child_item_id: Mapped[int] = mapped_column(ForeignKey("item.id"), index=True)
    qty: Mapped[Decimal] = mapped_column(BOM_QTY)  # 상위 1EA당 개수
    supply: Mapped[str] = mapped_column(Text)  # 같은 판 / 별도 생산 / 구매
    # 포장 방식 (12/24 결정 4): input 공정 투입(결합 공정에 넣어 같이 포장) / separate 별도 포장
    packing: Mapped[str] = mapped_column(Text, default="input", server_default="input")
    # 결합 공정: 공정 투입일 때만
    input_process_code: Mapped[str | None] = mapped_column(ForeignKey("process.code"))
    note: Mapped[str | None] = mapped_column(Text)

    child: Mapped[Item] = relationship(foreign_keys=[child_item_id], lazy="joined")


class RoutingLine(IdMixin, AuditMixin, Base):
    """기본 라우팅 줄 (설계서 4.4 ①). 같은 공정이 여러 줄에 나올 수 있다.

    판 먼저 구조 (12/24): 분할 전 공정(출력~탈지·싸바리)은 판의 줄(layout_id), 분할 뒤 공정
    (접착·조립)은 제품의 줄(item_id). 제품의 공정 = 기준 판 줄 + 제품 줄."""

    __tablename__ = "routing_line"
    __table_args__ = (
        UniqueConstraint("item_id", "seq"),
        UniqueConstraint("layout_id", "seq"),
        CheckConstraint("(item_id IS NULL) <> (layout_id IS NULL)", name="owner"),
    )

    item_id: Mapped[int | None] = mapped_column(ForeignKey("item.id"), index=True)
    layout_id: Mapped[int | None] = mapped_column(
        ForeignKey("layout.id", use_alter=True, name="fk_routing_line_layout_id_layout"),
        index=True,
    )
    seq: Mapped[int] = mapped_column(Integer)  # 10, 20, 30 …
    process_code: Mapped[str] = mapped_column(ForeignKey("process.code"))
    process_detail_id: Mapped[int | None] = mapped_column(ForeignKey("process_detail.id"))
    is_outsourced: Mapped[bool] = mapped_column(Boolean, default=False)
    partner_id: Mapped[int | None] = mapped_column(ForeignKey("partner.id"))
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("asset.id"))
    loss_rate: Mapped[Decimal | None] = mapped_column(RATE)  # 비우면 공정단가표 기본값
    lead_time_days: Mapped[Decimal | None] = mapped_column(Numeric(6, 2))
    note: Mapped[str | None] = mapped_column(Text)

    process: Mapped[Process] = relationship(lazy="joined")
    detail: Mapped[ProcessDetail | None] = relationship(lazy="joined")
    partner: Mapped[Partner | None] = relationship(lazy="joined")


class ProcessNote(IdMixin, AuditMixin, Base):
    """공정 비고 (12/26): 판·제품의 비고 탭에서 공정을 골라 적는다. 기본 비고는 판·품목의 비고 칸.
    공정 줄마다 적던 비고(routing_line.note)는 여기로 옮겼다.
    발주서에 제품을 넣으면 발주서 비고
    (order_note)로 복사되고, 작업지시에는 그 공정의 비고가 보인다."""

    __tablename__ = "process_note"
    __table_args__ = (
        UniqueConstraint("item_id", "process_code"),
        UniqueConstraint("layout_id", "process_code"),
        CheckConstraint("(item_id IS NULL) <> (layout_id IS NULL)", name="owner"),
    )

    item_id: Mapped[int | None] = mapped_column(ForeignKey("item.id"), index=True)
    layout_id: Mapped[int | None] = mapped_column(
        ForeignKey("layout.id", use_alter=True, name="fk_process_note_layout_id_layout"),
        index=True,
    )
    process_code: Mapped[str] = mapped_column(ForeignKey("process.code"))
    text: Mapped[str] = mapped_column(Text)

    process: Mapped[Process] = relationship(lazy="joined")


# ---------------------------------------------------------------- 단가


class PrepRate(IdMixin, AuditMixin, Base):
    """준비비 기준 단가 (12/24): 고객에게 청구하는 디자인비·목형비·박·수지판비의 기본값.
    영업이 관리한다. 견적·발주서 줄에 디자인·목형·판이 새로
    필요할 때 이 값이 들어가고, 없으면 0원.
    박·수지판비는 판 하나(필요한 박·형압판·수지판 칸 하나)마다. 적용 시작일이 늦은 것이 우선."""

    __tablename__ = "prep_rate"

    kind: Mapped[str] = mapped_column(Text, index=True)  # 코드표 prep_kind (12/26)
    amount: Mapped[Decimal] = mapped_column(MONEY, default=0)
    valid_from: Mapped[date | None] = mapped_column(Date)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[str | None] = mapped_column(Text)


class ToolingRate(IdMixin, AuditMixin, Base):
    """금형 단가 (12/17): 목형은 목형실, 박·형압판·수지판은 영업이 관리한다.
    발주 금액 기본값 = MAX(단가 × 기준 수량, 최소 금액). 협력사를 비우면 모든 업체 공통."""

    __tablename__ = "tooling_rate"
    __table_args__ = (
        CheckConstraint("kind IN ('die','foil','resin')", name="kind"),
        CheckConstraint("basis IN ('fixed','area','area_color')", name="basis"),
    )

    kind: Mapped[str] = mapped_column(Text, index=True)  # die 목형 / foil 박·형압판 / resin 수지판
    partner_id: Mapped[int | None] = mapped_column(ForeignKey("partner.id"))  # 비우면 공통
    basis: Mapped[str] = mapped_column(Text, default="fixed")  # 건당 / 시트 ㎡ / 시트 ㎡ × 도수
    unit_price: Mapped[Decimal] = mapped_column(UNIT_PRICE, default=0)
    min_charge: Mapped[Decimal] = mapped_column(MONEY, default=0)
    lead_time_days: Mapped[Decimal | None] = mapped_column(Numeric(6, 2))
    valid_from: Mapped[date | None] = mapped_column(Date)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[str | None] = mapped_column(Text)


# 공정 단가 조건 이름 (12/31)
RATE_PRESS = {"dg": "대국전", "hl": "하드롱", "out": "한계 초과"}
RATE_MATERIAL = {"paper": "원지만", "board": "원단", "mama": "원지+원지"}
RATE_PLY = {"single": "편면", "double": "양면"}


class ProcessRate(IdMixin, AuditMixin, Base):
    """공정단가표: 공정 + 세부 공정 + 작업장(사내)·외주처 행 (설계서 4.4, 13.2, 16.2)."""

    __tablename__ = "process_rate"
    __table_args__ = (
        CheckConstraint(
            "material_basis IS NULL OR material_basis IN ('plate','sheet','sheet_color','m2','ea')",
            name="material_basis",
        ),
        CheckConstraint("press IS NULL OR press IN ('dg','hl','out')", name="press"),
        CheckConstraint(
            "material IS NULL OR material IN ('paper','board','mama')", name="material"
        ),
        CheckConstraint("ply IS NULL OR ply IN ('single','double')", name="ply"),
        CheckConstraint("tier_basis IN ('sheet','ream','area')", name="tier_basis"),
    )

    process_code: Mapped[str] = mapped_column(ForeignKey("process.code"), index=True)
    process_detail_id: Mapped[int | None] = mapped_column(ForeignKey("process_detail.id"))
    partner_id: Mapped[int | None] = mapped_column(ForeignKey("partner.id"))  # 비우면 사내
    equipment_id: Mapped[int | None] = mapped_column(ForeignKey("equipment.id"))
    unit_code: Mapped[str] = mapped_column(ForeignKey("unit.code"))  # 과금 단위
    base_fee: Mapped[Decimal] = mapped_column(MONEY, default=0)  # 기본비
    unit_price: Mapped[Decimal] = mapped_column(UNIT_PRICE, default=0)  # 단위단가
    min_charge: Mapped[Decimal] = mapped_column(MONEY, default=0)  # 최소 정산 금액
    # 공정 원료비 (v1.4 3.4): 잉크·접착제 등은 재고로 두지 않고 기준 수량 × 원료비 단가
    material_price: Mapped[Decimal] = mapped_column(UNIT_PRICE, default=0, server_default="0")
    material_basis: Mapped[str | None] = mapped_column(Text)  # 판 / 매×도수 / ㎡ / 매 / EA
    std_loss_rate: Mapped[Decimal | None] = mapped_column(RATE)  # 표준 로스율 (4.5)
    lead_time_days: Mapped[Decimal | None] = mapped_column(Numeric(6, 2))
    valid_from: Mapped[date | None] = mapped_column(Date)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[str | None] = mapped_column(Text)
    # box_cals 공정 단가 (12/31, 가이드 3.2): 외주·사내 원가가 쓴다. 견적은 7단계에서
    # 조건: 비우면 모두에 적용
    press: Mapped[str | None] = mapped_column(Text)  # dg 대국전 / hl 하드롱 / out 한계 초과
    material: Mapped[str | None] = mapped_column(Text)  # paper 원지만 / board 원단 / mama 원지+원지
    flutes: Mapped[str | None] = mapped_column(Text)  # 골 코드, 쉼표로 여러 개
    ply: Mapped[str | None] = mapped_column(Text)  # single 편면 / double 양면
    up_from: Mapped[int | None] = mapped_column(Integer)  # 조 수 범위
    up_to: Mapped[int | None] = mapped_column(Integer)
    printed: Mapped[bool | None] = mapped_column(Boolean)  # 같은 면에 원색 인쇄가 있나
    # 계산: 비우거나 0이면 지금 식과 같다
    min_unit: Mapped[Decimal | None] = mapped_column(UNIT_PRICE)  # 장당 최저 단가
    setup_fee: Mapped[Decimal] = mapped_column(MONEY, default=0, server_default="0")
    spot_fee: Mapped[Decimal] = mapped_column(MONEY, default=0, server_default="0")  # 별색 1도마다
    special_fee: Mapped[Decimal] = mapped_column(
        MONEY, default=0, server_default="0"
    )  # 특별색 1도마다
    equiv_colors: Mapped[int | None] = mapped_column(Integer)  # 환산도수 고정
    spot_only_min: Mapped[str | None] = mapped_column(Text)  # 별색 단독 최소 "3:250000,4:400000"
    tier_basis: Mapped[str] = mapped_column(Text, default="sheet", server_default="sheet")
    tier_linear: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # 견적마다 담당자가 단가를 넣는 공정 (0원에서 시작)
    needs_price: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    tiers: Mapped[list[ProcessRateTier]] = relationship(
        cascade="all, delete-orphan", order_by="ProcessRateTier.start"
    )

    @property
    def conditions(self) -> str:
        """목록에 보일 조건·구간 한 줄 (12/31)."""
        up = ""
        if self.up_from is not None or self.up_to is not None:
            up = f"{self.up_from or ''}~{self.up_to or ''}조"
        printed = None if self.printed is None else f"인쇄 {'있음' if self.printed else '없음'}"
        parts = (
            RATE_PRESS.get(self.press or ""),
            RATE_MATERIAL.get(self.material or ""),
            f"{self.flutes}골" if self.flutes else None,
            RATE_PLY.get(self.ply or ""),
            up,
            printed,
            f"구간 {len(self.tiers)}개" if self.tiers else None,
        )
        return " · ".join(p for p in parts if p)


class ProcessRateTier(IdMixin, AuditMixin, Base):
    """공정 단가 구간 (12/31): 기준 수량(매·연·㎡) 이상 → 단가."""

    __tablename__ = "process_rate_tier"
    __table_args__ = (UniqueConstraint("rate_id", "start"),)

    rate_id: Mapped[int] = mapped_column(
        ForeignKey("process_rate.id", ondelete="CASCADE"), index=True
    )
    start: Mapped[Decimal] = mapped_column(UNIT_PRICE)
    unit_price: Mapped[Decimal] = mapped_column(UNIT_PRICE)
    min_unit: Mapped[Decimal | None] = mapped_column(UNIT_PRICE)  # 이 구간의 장당 최저 단가


class MaterialPrice(IdMixin, AuditMixin, Base):
    """부자재·부속품·구매품 단가 (공급사별, J42·J44: 현재 단가만 이관).
    원지·원단은 규격마다 단가가 달라 표준 단가(SheetPrice)만 쓴다 (12/20)."""

    __tablename__ = "material_price"
    __table_args__ = (CheckConstraint("basis IN ('ea','sheet','fixed')", name="basis"),)

    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"), index=True)
    partner_id: Mapped[int] = mapped_column(ForeignKey("partner.id"))
    price_unit: Mapped[str] = mapped_column(ForeignKey("unit.code"))  # 연·매·㎡·kg·EA
    unit_price: Mapped[Decimal] = mapped_column(UNIT_PRICE)
    # 견적에서 부속품을 고를 때의 처음 기준 (12/31): ea 개당 / sheet 매당 / fixed 고정
    basis: Mapped[str | None] = mapped_column(Text)
    valid_from: Mapped[date | None] = mapped_column(Date)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[str | None] = mapped_column(Text)


class SheetPrice(IdMixin, AuditMixin, SheetSizeMixin, Base):
    """원지·원단 공급사별 표준 단가 (12/14). 견적·선발주·발주가 모두 이 단가를 쓴다 (12/20).

    원지(P) = 공급사 × 지종 × 평량 × 규격, 원단(S) = 공급사 × 지종(지종배합) × 골 × 규격.
    규격(장·폭)을 비우면 그 지종·평량(골)의 모든 규격에 쓰는 단가다 (연·㎡·kg 단위로).
    단위: 매 / 연(500매) / ㎡ / kg(원지: 평량 × 면적)."""

    __tablename__ = "sheet_price"
    __table_args__ = (
        CheckConstraint("category IN ('P','S')", name="category"),
        CheckConstraint("price_unit IN ('SHT','REAM','M2','KG')", name="price_unit"),
        CheckConstraint(
            "category <> 'P' OR (paper_type IS NOT NULL AND gsm IS NOT NULL)", name="paper_spec"
        ),
        CheckConstraint(
            "category <> 'S' OR (mix IS NOT NULL AND flute IS NOT NULL)", name="board_spec"
        ),
    )

    partner_id: Mapped[int] = mapped_column(ForeignKey("partner.id"), index=True)
    category: Mapped[str] = mapped_column(Text)  # P 원지 / S 원단
    paper_type: Mapped[str | None] = mapped_column(Text)  # 원지 지종 (code_value paper_type)
    gsm: Mapped[int | None] = mapped_column(Integer)  # 원지 평량
    flute: Mapped[str | None] = mapped_column(Text)  # 원단 골 (code_value flute)
    mix: Mapped[str | None] = mapped_column(Text)  # 원단 지종 = 지종배합 (code_value mix)
    # sheet_length·sheet_width: 비우면 규격 무관
    price_unit: Mapped[str] = mapped_column(Text, default="SHT")
    unit_price: Mapped[Decimal] = mapped_column(UNIT_PRICE)
    valid_from: Mapped[date | None] = mapped_column(Date)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[str | None] = mapped_column(Text)
    # box_cals 단가표 (12/31, 가이드 3.2). 칸만 있고 계산에는 아직 쓰지 않는다 (3단계)
    discount_rate: Mapped[Decimal | None] = mapped_column(RATE)  # 참고: 단가는 할인한 값
    order_unit: Mapped[int | None] = mapped_column(Integer)  # 발주 단위 (매)
    variant_margin: Mapped[int | None] = mapped_column(Integer)  # 변규격 여유 mm
    oversize_rate: Mapped[Decimal | None] = mapped_column(RATE)  # 규격 초과 할증

    partner: Mapped[Partner] = relationship(lazy="joined")
    sizes: Mapped[list[SheetPriceSize]] = relationship(
        cascade="all, delete-orphan", order_by="SheetPriceSize.id"
    )


class SheetPriceSize(IdMixin, AuditMixin, Base):
    """표준 단가 줄의 전지 크기 (12/31). 연 단가 종이는 크기마다 연 단가."""

    __tablename__ = "sheet_price_size"

    price_id: Mapped[int] = mapped_column(
        ForeignKey("sheet_price.id", ondelete="CASCADE"), index=True
    )
    sheet_length: Mapped[int] = mapped_column(Integer)
    sheet_width: Mapped[int] = mapped_column(Integer)
    no_flip: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false"
    )  # 돌려 앉히지 않음
    ream_price: Mapped[Decimal | None] = mapped_column(UNIT_PRICE)


# ---------------------------------------------------------------- 판 구성


class Layout(IdMixin, AuditMixin, VersionMixin, LinerSizeMixin, Base):
    """판 (설계서 6장, v1.4 3.5, 12/24 판 먼저 구조). 머리 = 판 사양, 줄(LayoutLine) = 판 구성.

    판 사양: 원지·원단·합지, 시트 규격, 칼사이즈(목형과 1:1), 인쇄 방식·도수, 코팅·후가공,
    분할 전 공정(RoutingLine.layout_id). 같은 판의 제품은 같은 공정으로 만든다.
    영업이 견적·품목 등록에서 만들고(작성), 목형실이 시트 규격·칼사이즈·목형을 맞춰 확정한다.
    확정 뒤에도 목형을 발주하기 전에는 같은 버전 안에서 고칠 수 있다. 목형을 발주하면 잠긴다.
    원지·원단이 바뀌면 새 버전 (12/24).
    """

    __tablename__ = "layout"
    __table_args__ = (
        CheckConstraint(LINER_PAIR, name="liner_size"),
        CheckConstraint("layout_type IN ('single','mixed')", name="layout_type"),
        CheckConstraint("status IN ('draft','confirmed','stopped')", name="status"),
        CheckConstraint(
            "print_method IS NULL OR print_method IN ('offset','flexo','uv','none')",
            name="print_method",
        ),
        CheckConstraint(
            "production_type IS NULL OR production_type IN ('paper','board','paper_board')",
            name="production_type",
        ),
        CheckConstraint(
            "resin_plate_supply IS NULL OR resin_plate_supply IN ('company','partner')",
            name="resin_plate_supply",
        ),
    )

    code: Mapped[str] = mapped_column(Text, unique=True)
    name: Mapped[str] = mapped_column(Text)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customer.id"), index=True)
    serial: Mapped[int] = mapped_column(Integer)
    layout_version: Mapped[int] = mapped_column(Integer, default=1)
    # 앉힌 품목 수로 정해진다: single 독판, mixed 합판 (12/21)
    layout_type: Mapped[str] = mapped_column(Text, default="single", server_default="single")
    sheet_item_id: Mapped[int | None] = mapped_column(ForeignKey("item.id"))
    liner_item_id: Mapped[int | None] = mapped_column(ForeignKey("item.id"))  # 합지 원단
    # 시트 규격 = 제품의 원지 규격 (원단만이면 원단 규격). 작성 중에는 비어 있을 수 있다
    sheet_length: Mapped[int | None] = mapped_column(Integer)
    sheet_width: Mapped[int | None] = mapped_column(Integer)
    # 원지·원단 조합 (원지만 / 원단만 / 원지+원단)과 싸바리: 판의 공정이 정해진다
    production_type: Mapped[str | None] = mapped_column(Text)
    sabari: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # 인쇄 (v1.4 3.2): 영업이 넣은 값이 요청값, 디자인부가 확정한다. 확정 뒤 바뀌면 확정이 풀린다
    print_method: Mapped[str | None] = mapped_column(Text)
    front_colors: Mapped[int | None] = mapped_column(Integer)
    front_spot: Mapped[int | None] = mapped_column(Integer)
    back_colors: Mapped[int | None] = mapped_column(Integer)
    back_spot: Mapped[int | None] = mapped_column(Integer)
    print_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    print_confirmed_by: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))
    print_requested: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    print_confirm_reason: Mapped[str | None] = mapped_column(Text)
    coating: Mapped[str | None] = mapped_column(Text)  # 코팅 (OP02 세부 공정 코드, 쉼표)
    finishes: Mapped[str | None] = mapped_column(Text)  # 후가공 (OP03 세부 공정 코드, 쉼표)
    resin_plate_supply: Mapped[str | None] = mapped_column(Text)  # 원단 외주 인쇄 수지판
    # 칼사이즈 (목형과 1:1, 판에 하나, 12/24). 목형실이 확정하고, 확정 뒤 바뀌면 풀린다
    blank_length: Mapped[Decimal | None] = mapped_column(MM)
    blank_width: Mapped[Decimal | None] = mapped_column(MM)
    blank_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    blank_confirmed_by: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))
    sheet_area: Mapped[Decimal | None] = mapped_column(AREA)
    effective_area: Mapped[Decimal | None] = mapped_column(AREA)
    utilization: Mapped[Decimal | None] = mapped_column(RATE)
    total_up: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(Text, default="draft")
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirmed_by: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))
    # 디자인 의뢰에서 만든 판 구성 (v1.4 3.8). 의뢰 하나에 판 구성 여러 개 가능
    request_id: Mapped[int | None] = mapped_column(
        ForeignKey("design_request.id", use_alter=True, name="fk_layout_request_id_design_request"),
        index=True,
    )
    # 견적에서 만든 판 구성 (12/15, 3.9 R2): 코드는 임시, 목형실이 확정할 때 정식 코드가 붙는다
    quote_id: Mapped[int | None] = mapped_column(
        ForeignKey("quote.id", use_alter=True, name="fk_layout_quote_id_quote")
    )
    code_pending: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # 목형 발주
    locked_reason: Mapped[str | None] = mapped_column(Text)
    # 판배열 파일 (12/17): 목형실이 판 구성과 함께 올린다. 생산·외주처는 받아 쓰기만 (G5)
    file_id: Mapped[int | None] = mapped_column(ForeignKey("file_object.id"))
    # 목형실 수정 → 영업 확인 (12/15): 처음 고치기 전 값(origin), 확정 때 바뀐 내용(changes)
    origin: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    changes: Mapped[list[str] | None] = mapped_column(JSONB)
    changes_ack_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    changes_ack_by: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[str | None] = mapped_column(Text)
    # 판배열 (12/29): 구성·조·시트 크기·칼사이즈·판배열 파일·잠금·목형은 판배열에서 온다.
    # 판의 같은 칸은 판배열의 사본이다 (dielines.push). 판 사양은 판에만 있다
    dieline_id: Mapped[int | None] = mapped_column(ForeignKey("dieline.id"), index=True)

    customer: Mapped[Customer] = relationship(lazy="joined")
    lines: Mapped[list[LayoutLine]] = relationship(
        cascade="all, delete-orphan", order_by="LayoutLine.seq", lazy="selectin"
    )
    dieline: Mapped[Dieline | None] = relationship(lazy="joined")

    @property
    def size(self) -> SheetSize:
        """시트 자재 규격. 합지 원단은 liner_size (12/20)."""
        return SheetSize(self.sheet_length, self.sheet_width)

    @property
    def sheets(self) -> list[tuple[int, SheetSize]]:
        """이 판 구성이 쓰는 (원지·원단 품목 id, 규격): 시트 자재, 합지 원단.
        소요·발주·재고를 자재마다 자기 규격으로 잡는다."""
        pairs = ((self.sheet_item_id, self.size), (self.liner_item_id, self.liner_size))
        return [(i, size) for i, size in pairs if i]

    def size_of(self, item_id: int) -> SheetSize:
        """이 판 구성에서 그 자재의 규격."""
        return dict(reversed(self.sheets)).get(item_id, NO_SIZE)

    @property
    def sizes_text(self) -> str:
        return sizes_text(self.size, self.liner_size)


class LayoutLine(IdMixin, AuditMixin, Base):
    __tablename__ = "layout_line"
    __table_args__ = (UniqueConstraint("layout_id", "item_id"),)

    layout_id: Mapped[int] = mapped_column(ForeignKey("layout.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer, default=10)
    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"))
    up: Mapped[int] = mapped_column(Integer)  # 조 (한 판에 앉힌 개수)
    # 부속품 표시 (12/15, 견적 판 구성): 배부 0, 몫은 본체로. 구성품(같은 판)이 아니어도
    is_accessory: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    piece_area: Mapped[Decimal | None] = mapped_column(AREA)  # 칼사이즈 면적 (사용률 참고)
    occupied_area: Mapped[Decimal | None] = mapped_column(AREA)  # 조 × 칼사이즈 면적
    # 배부 비율: 조 수 기준, 같은 판 부속품은 0 (변경 검토 2.6)
    allocation_ratio: Mapped[Decimal | None] = mapped_column(RATE)
    # 비교용: 단 면적 (장+폭)×2×고 × 조 기준으로 배부했다면 (12/14). 비교할 수 없으면 비움
    compare_ratio: Mapped[Decimal | None] = mapped_column(RATE)

    item: Mapped[Item] = relationship(lazy="joined")


# ---------------------------------------------------------------- 칼선 (12/29)


class DielineSet(IdMixin, AuditMixin, Base):
    """칼선 (흐름 개편 14.2, 12/29 회의): 견적 하나에 칼선 하나.

    영업이 견적에서 칼선을 의뢰하면 견적의 박스가 박스 줄(DielineBox)로 들어온다.
    목형실이 박스마다 칼선 도면을 올리고, 판배열(Dieline)을 여러 개 만든다
    (A+B 합판, A 독판 …): 판배열마다 앉힌 박스·조, 시트 규격, 칼사이즈 하나(기준 원지/원단),
    합판 도면, 목형. 칼선 확정 = 판배열 모두 확정 (목형은 없어도 된다).
    고치면 새 버전 (같은 일련, 버전 +1, 박스·판배열을 복사)."""

    __tablename__ = "dieline_set"
    __table_args__ = (CheckConstraint("status IN ('draft','confirmed','stopped')", name="status"),)

    code: Mapped[str] = mapped_column(Text, unique=True)
    name: Mapped[str] = mapped_column(Text)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customer.id"), index=True)
    # 칼선을 의뢰한 견적 (예전 판에서 옮긴 칼선은 없음)
    quote_id: Mapped[int | None] = mapped_column(
        ForeignKey("quote.id", use_alter=True, name="fk_dieline_set_quote_id_quote"), index=True
    )
    serial: Mapped[int] = mapped_column(Integer)
    version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(Text, default="draft")
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirmed_by: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))
    # 칼선 의뢰 (처음 만든 의뢰, 참고)
    request_id: Mapped[int | None] = mapped_column(
        ForeignKey(
            "design_request.id", use_alter=True, name="fk_dieline_set_request_id_design_request"
        )
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[str | None] = mapped_column(Text)

    customer: Mapped[Customer] = relationship(lazy="joined")
    boxes: Mapped[list[DielineBox]] = relationship(
        cascade="all, delete-orphan", order_by="DielineBox.seq", lazy="selectin"
    )
    dielines: Mapped[list[Dieline]] = relationship(
        back_populates="set", order_by="Dieline.seq", lazy="selectin"
    )


class DielineBox(IdMixin, AuditMixin, Base):
    """칼선의 박스 줄: 견적의 박스(견적품·제품). 박스마다 칼선 도면은 목형 파일(cutline)로."""

    __tablename__ = "dieline_box"
    __table_args__ = (UniqueConstraint("set_id", "item_id"),)

    set_id: Mapped[int] = mapped_column(ForeignKey("dieline_set.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer, default=10)
    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"))
    note: Mapped[str | None] = mapped_column(Text)

    item: Mapped[Item] = relationship(lazy="joined")


class Dieline(IdMixin, AuditMixin, Base):
    """판배열 (12/29 회의): 칼선(DielineSet) 안에 여러 개. 앉힌 박스·조(DielineLine), 시트 규격,
    칼사이즈 하나(그 판배열 기준, 기준 원지/원단), 합판 도면(file_id), 목형(die_id).

    판 = 판배열 + 사양: 판의 구성·조·시트·칼사이즈·판배열 파일·잠금은 판배열의 사본이다
    (dielines.push). 같은 판배열의 판들은 목형 하나를 함께 쓴다. 목형을 발주하면 잠긴다.
    status는 칼선(묶음)을 따른다 (칼선 확정 = 판배열 확정). 하나만 빼면 stopped."""

    __tablename__ = "dieline"
    __table_args__ = (
        CheckConstraint("status IN ('draft','confirmed','stopped')", name="status"),
        CheckConstraint("layout_type IN ('single','mixed')", name="layout_type"),
    )

    set_id: Mapped[int] = mapped_column(ForeignKey("dieline_set.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer, default=1)
    code: Mapped[str] = mapped_column(Text, unique=True)  # 칼선 코드-순번 (K…-1)
    name: Mapped[str] = mapped_column(Text)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customer.id"), index=True)
    material: Mapped[str | None] = mapped_column(Text)  # 기준 원지/원단 (칼사이즈가 맞는 자재)
    layout_type: Mapped[str] = mapped_column(Text, default="single", server_default="single")
    total_up: Mapped[int | None] = mapped_column(Integer)
    sheet_length: Mapped[int | None] = mapped_column(Integer)
    sheet_width: Mapped[int | None] = mapped_column(Integer)
    blank_length: Mapped[Decimal | None] = mapped_column(MM)
    blank_width: Mapped[Decimal | None] = mapped_column(MM)
    blank_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    blank_confirmed_by: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))
    status: Mapped[str] = mapped_column(Text, default="draft")
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirmed_by: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # 목형 발주
    locked_reason: Mapped[str | None] = mapped_column(Text)
    file_id: Mapped[int | None] = mapped_column(ForeignKey("file_object.id"))  # 지금 합판 도면
    # 지금 쓰는 목형 (판배열 ──< 목형, 바꿔 끼울 수 있다). 판의 목형 칸(LayoutTool MD)은 사본
    die_id: Mapped[int | None] = mapped_column(
        ForeignKey("asset.id", use_alter=True, name="fk_dieline_die_id_asset")
    )
    # 목형 의뢰 (목형 작업 「의뢰」): 발주서 전환 때 저절로 (3단계), 그 전에는 버튼으로
    die_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    die_requested_by: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[str | None] = mapped_column(Text)

    customer: Mapped[Customer] = relationship(lazy="joined")
    set: Mapped[DielineSet] = relationship(back_populates="dielines", lazy="joined")
    lines: Mapped[list[DielineLine]] = relationship(
        cascade="all, delete-orphan", order_by="DielineLine.seq", lazy="selectin"
    )


class DielineLine(IdMixin, AuditMixin, Base):
    """판배열에 앉힌 박스와 조."""

    __tablename__ = "dieline_line"
    __table_args__ = (UniqueConstraint("dieline_id", "item_id"),)

    dieline_id: Mapped[int] = mapped_column(ForeignKey("dieline.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer, default=10)
    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"))
    up: Mapped[int] = mapped_column(Integer)
    is_accessory: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    item: Mapped[Item] = relationship(lazy="joined")


# ---------------------------------------------------------------- 금형·판 자산


class Asset(IdMixin, AuditMixin, Base):
    """금형·판 (설계서 19장). CTP 판은 들어가지 않는다.

    회계상 자산으로 관리하지 않는다 (변경 검토 2.9): 번호·위치·판 구성 연결만.
    code = 목형 ID (구분 + 일련 6, 바뀌지 않음). mgmt_no = 관리번호 (목형실, 보관 위치를
    옮기면 바뀜, 폐기 안 된 것끼리 유일). 바뀐 관리번호는 asset_number_log에 남는다."""

    __tablename__ = "asset"
    __table_args__ = (
        CheckConstraint("owner IS NULL OR owner IN ('company','customer')", name="owner"),
        CheckConstraint("status IN ('active','repair','disposed')", name="status"),
        Index(
            "uq_asset_mgmt_no_in_use",
            "kind",
            "mgmt_no",
            unique=True,
            postgresql_where=text("status <> 'disposed' AND mgmt_no IS NOT NULL"),
        ),
    )

    code: Mapped[str] = mapped_column(Text, unique=True)
    kind: Mapped[str] = mapped_column(Text)  # MD 목형 / MP 플렉소 수지판 / MT 박·형압판
    name: Mapped[str] = mapped_column(Text)
    mgmt_no: Mapped[str | None] = mapped_column(Text, index=True)  # 관리번호 (목형실)
    outsource_no: Mapped[str | None] = mapped_column(Text)  # 외주관리번호 (선택)
    customer_id: Mapped[int | None] = mapped_column(ForeignKey("customer.id"))  # 범용은 비움
    owner: Mapped[str | None] = mapped_column(Text)  # 선택 (고객 소유는 폐기·반환 때 동의)
    layout_id: Mapped[int | None] = mapped_column(ForeignKey("layout.id"))
    item_id: Mapped[int | None] = mapped_column(ForeignKey("item.id"))
    process_detail_id: Mapped[int | None] = mapped_column(ForeignKey("process_detail.id"))
    maker_partner_id: Mapped[int | None] = mapped_column(ForeignKey("partner.id"))
    made_on: Mapped[date | None] = mapped_column(Date)
    cost: Mapped[Decimal | None] = mapped_column(MONEY)
    location_id: Mapped[int | None] = mapped_column(ForeignKey("location.id"))
    # 지금 있는 외주처 (12/17): 비면 사내. 사급 출고 → 외주처 수령 확인, 반납 → 사내 수령 확인
    holder_partner_id: Mapped[int | None] = mapped_column(ForeignKey("partner.id"), index=True)
    use_count: Mapped[int] = mapped_column(Integer, default=0)
    life_count: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(Text, default="active")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[str | None] = mapped_column(Text)


class LayoutTool(IdMixin, AuditMixin, Base):
    """판 구성 ↔ 목형·판 (12/17). 판배열 하나에 칸마다 하나: 목형 1, 수지판 1,
    박·형압판은 후가공 세부 공정(금박·형압 …)마다 1. 같은 목형·판을 여러 판 구성이 함께 쓴다
    (판배열 n : 목형·판 1, 같은 고객끼리). 새 버전은 연결을 이어받는다.
    Asset.layout_id는 처음 만든 판 구성(참고)이고, 쓰는 곳은 이 표로 찾는다."""

    __tablename__ = "layout_tool"
    __table_args__ = (
        CheckConstraint("kind IN ('MD','MP','MT')", name="kind"),
        Index(
            "uq_layout_tool_slot",
            "layout_id",
            "kind",
            "process_detail_id",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
    )

    layout_id: Mapped[int] = mapped_column(ForeignKey("layout.id"), index=True)
    kind: Mapped[str] = mapped_column(Text)  # 칸: MD 목형 / MP 수지판 / MT 박·형압판
    process_detail_id: Mapped[int | None] = mapped_column(ForeignKey("process_detail.id"))
    asset_id: Mapped[int] = mapped_column(ForeignKey("asset.id"), index=True)

    asset: Mapped[Asset] = relationship(lazy="joined")
    detail: Mapped[ProcessDetail | None] = relationship(lazy="joined")


class AssetNumberLog(IdMixin, AuditMixin, Base):
    """관리번호·보관 위치 변경 이력 (변경 검토 2.8). 예전 관리번호로도 찾을 수 있게."""

    __tablename__ = "asset_number_log"

    asset_id: Mapped[int] = mapped_column(ForeignKey("asset.id"), index=True)
    mgmt_no: Mapped[str | None] = mapped_column(Text, index=True)  # 바뀌기 전 관리번호
    location_id: Mapped[int | None] = mapped_column(ForeignKey("location.id"))  # 바뀌기 전 위치
    reason: Mapped[str | None] = mapped_column(Text)

    location: Mapped[Location | None] = relationship(lazy="joined")


# 판 구성 상태 변경 기록 (12/21): 관리 › 문서 조회 이력용
from app.domain.masterdata import rules as _rules  # noqa: E402

track_status("layout", _rules.LAYOUT_STATUS)
track_status("dieline", _rules.LAYOUT_STATUS)
track_status("dieline_set", _rules.LAYOUT_STATUS)
