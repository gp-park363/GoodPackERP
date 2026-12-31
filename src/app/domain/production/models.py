"""Job·준비 작업 (설계서 7.4·10.1, 개발 계획 M3).

Job은 발주서 확정 시 같은 판 구성을 지정한 라인 묶음마다
하나 생긴다. 항상 발주서 1건에 속한다.
"""

from __future__ import annotations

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
    Numeric,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.activity import ActivityMixin, track_status
from app.core.db import AuditMixin, Base, IdMixin, VersionMixin
from app.domain.masterdata.models import (
    QTY,
    RATE,
    Equipment,
    Item,
    Layout,
    Partner,
    Process,
    ProcessDetail,
)
from app.domain.sales.models import Design, SalesOrder, SalesOrderLine

JOB_STATUSES = (
    "created",
    "review",  # 분할 납품: 생산관리 확인 대기 (작업지시 없음, 12/18)
    "preparing",
    "ready",
    "running",
    "hold",
    "split",
    "closed",
    "cancelled",
)
# 더 이상 계획·자재·외주 대상이 아닌 Job (Split 뒤는 개체 Lot이 이어 간다)
JOB_ENDED = ("split", "closed", "cancelled")


class Job(IdMixin, AuditMixin, VersionMixin, ActivityMixin, Base):
    __tablename__ = "job"
    __table_args__ = (
        CheckConstraint(f"status IN {JOB_STATUSES}", name="status"),
        # 발주서·판 구성마다 Job 하나. 분할 납품 후공정 Lot(하위 Job)은 같은 발주서·판 구성을
        # 쓴다
        Index(
            "uq_job_order_layout",
            "order_id",
            "layout_id",
            unique=True,
            postgresql_where=text("parent_job_id IS NULL AND supplement_of_id IS NULL"),
        ),
    )

    code: Mapped[str] = mapped_column(Text, unique=True)  # SO-20261126-001-J01 (미결 28)
    order_id: Mapped[int] = mapped_column(ForeignKey("sales_order.id"), index=True)
    layout_id: Mapped[int] = mapped_column(ForeignKey("layout.id"))
    status: Mapped[str] = mapped_column(Text, default="created")
    input_sheets: Mapped[int] = mapped_column(Integer)  # 계획 투입 시트 (여분 포함, 7.5)
    spare_sheets: Mapped[int] = mapped_column(Integer, default=0)
    plates: Mapped[int] = mapped_column(Integer, default=0)  # 계획 판 수
    # CTP 표시 (12/31): 발주서 줄에서. 판재·판비는 같고 출력실이 보고 필름 출력을 판단한다
    ctp: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    yield_rate: Mapped[Decimal] = mapped_column(RATE)  # 누적 수율
    due_date: Mapped[date | None] = mapped_column(Date)  # 라인 납기 중 가장 빠른 날
    ready_date: Mapped[date | None] = mapped_column(Date)  # 편성 가능일 (14.4), 확약 대기면 비움
    expected_done: Mapped[date | None] = mapped_column(Date)  # 예상 완료일
    hold_reason: Mapped[str | None] = mapped_column(Text)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # 손실 원가 월
    note: Mapped[str | None] = mapped_column(Text)
    # Job Lot 재공 (7.6): Split 전 시트가 어디(사내/외주처)에 몇 매 있는지. 수령 확인으로만 바뀐다.
    wip_partner_id: Mapped[int | None] = mapped_column(ForeignKey("partner.id"))
    wip_qty: Mapped[Decimal | None] = mapped_column(QTY)
    # 분할 납품 후공정 Lot (12/18): 인쇄까지 한 모 Job의 하위 Job. 인쇄 뒤 공정만 이 수량으로
    parent_job_id: Mapped[int | None] = mapped_column(ForeignKey("job.id"), index=True)
    lot_no: Mapped[int | None] = mapped_column(Integer)
    # 부족분 추가 생산 (12/18): 불량으로 모자란 수량을 같은 판 구성으로 다시 만드는 보충 Job
    supplement_of_id: Mapped[int | None] = mapped_column(ForeignKey("job.id"), index=True)

    order: Mapped[SalesOrder] = relationship(lazy="joined")
    layout: Mapped[Layout] = relationship(lazy="joined")
    items: Mapped[list[JobItem]] = relationship(
        cascade="all, delete-orphan", order_by="JobItem.id", lazy="selectin"
    )
    routing: Mapped[list[JobRouting]] = relationship(
        cascade="all, delete-orphan", order_by="JobRouting.seq", lazy="selectin"
    )
    prep_tasks: Mapped[list[PrepTask]] = relationship(
        cascade="all, delete-orphan", order_by="PrepTask.code", lazy="selectin"
    )
    work_orders: Mapped[list[WorkOrder]] = relationship(
        cascade="all, delete-orphan",
        order_by="[WorkOrder.piece_lot_id.nulls_first(), WorkOrder.routing_seq]",
        lazy="selectin",
    )


class JobItem(IdMixin, AuditMixin, Base):
    """Job 상세: 판 구성 품목별 필요·예상·초과 수량 (7.4)."""

    __tablename__ = "job_item"
    __table_args__ = (CheckConstraint("demand_kind IN ('order','bom')", name="demand_kind"),)

    job_id: Mapped[int] = mapped_column(ForeignKey("job.id"), index=True)
    order_line_id: Mapped[int] = mapped_column(ForeignKey("sales_order_line.id"))
    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"))
    demand_kind: Mapped[str] = mapped_column(Text)
    design_id: Mapped[int | None] = mapped_column(ForeignKey("design.id"))
    up: Mapped[int] = mapped_column(Integer)
    required_qty: Mapped[Decimal] = mapped_column(QTY)
    expected_qty: Mapped[Decimal] = mapped_column(QTY)
    overrun_qty: Mapped[Decimal] = mapped_column(QTY)

    item: Mapped[Item] = relationship(lazy="joined")
    order_line: Mapped[SalesOrderLine] = relationship(lazy="joined")
    design: Mapped[Design | None] = relationship(lazy="joined")


class JobRouting(IdMixin, AuditMixin, Base):
    """확정 라우팅: Split 전 공통 구간, 공정별 사내/외주·외주처 (7.4, 4.4 ③)."""

    __tablename__ = "job_routing"
    __table_args__ = (UniqueConstraint("job_id", "seq"),)

    job_id: Mapped[int] = mapped_column(ForeignKey("job.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    process_code: Mapped[str] = mapped_column(ForeignKey("process.code"))
    process_detail_id: Mapped[int | None] = mapped_column(ForeignKey("process_detail.id"))
    is_outsourced: Mapped[bool] = mapped_column(Boolean, default=False)
    partner_id: Mapped[int | None] = mapped_column(ForeignKey("partner.id"))

    process: Mapped[Process] = relationship(lazy="joined")
    detail: Mapped[ProcessDetail | None] = relationship(lazy="joined")
    partner: Mapped[Partner | None] = relationship(lazy="joined")


class PrepTask(IdMixin, AuditMixin, Base):
    """준비 작업 PP02~05 (10.1). 해당 공정의 착수 조건으로 연결된다 (11.4, M4).

    v1.4 3.8: 목형(PP03)은 디자인 의뢰의 판 구성에서 발주서 전에 시작한다 (Job은 나중에 연결).
    발주서가 무산되면 목형비를 옵션에 따라 처리한다 (3.11).
    """

    __tablename__ = "prep_task"
    __table_args__ = (
        UniqueConstraint("job_id", "task_code"),
        CheckConstraint("status IN ('open','working','done','skipped')", name="status"),
        CheckConstraint(
            "cost_option IS NULL OR cost_option IN ('charge','company','asset','dispose')",
            name="cost_option",
        ),
    )

    code: Mapped[str] = mapped_column(Text, unique=True)  # SO-…-J01-PP02, L…-PP03
    job_id: Mapped[int | None] = mapped_column(ForeignKey("job.id"), index=True)
    request_id: Mapped[int | None] = mapped_column(ForeignKey("design_request.id"), index=True)
    layout_id: Mapped[int | None] = mapped_column(ForeignKey("layout.id"), index=True)
    # 목형(PP03)은 칼선마다 (12/29): 같은 칼선의 판들이 목형 하나를 함께 쓴다
    dieline_id: Mapped[int | None] = mapped_column(ForeignKey("dieline.id"), index=True)
    task_code: Mapped[str] = mapped_column(Text)  # PP02 ~ PP05
    # 발주 (목형 업체·금액) → 완료 시 자산(MD) 등록
    partner_id: Mapped[int | None] = mapped_column(ForeignKey("partner.id"))
    cost: Mapped[Decimal | None] = mapped_column(Numeric(14, 0))
    ordered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("asset.id"))
    # 박·수지판 납품처 (12/17): 그 판을 쓰는 공정이 외주면 그 외주처로 바로. 비면 사내 입고
    deliver_partner_id: Mapped[int | None] = mapped_column(ForeignKey("partner.id"), index=True)
    # 발주서 무산 시 비용 처리: 고객 청구 / 회사 부담 / 자산 보유 / 폐기 (3.11)
    cost_option: Mapped[str | None] = mapped_column(Text)
    cost_decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cost_decided_by: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))
    cost_note: Mapped[str | None] = mapped_column(Text)
    # 고객 청구로 정한 목형비의 청구 (12.4): 청구일 = 매출일, 금액은 원가와 다를 수 있다
    billed_on: Mapped[date | None] = mapped_column(Date, index=True)
    billed_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 0))
    billed_by: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))
    # 예전 판배열(PP02) 파일 이력. 12/17부터 판배열 파일은 판 구성(layout.file_id)에
    file_id: Mapped[int | None] = mapped_column(ForeignKey("file_object.id"))
    # 박·수지판 발주에 연결한 후가공 금형 파일 (12/25): 디자인 파일에서 고른다
    design_file_id: Mapped[int | None] = mapped_column(ForeignKey("design_file.id"))
    reason: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, default="open")
    due_date: Mapped[date | None] = mapped_column(Date)
    assignee_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("app_user.id"))
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(Text)

    partner: Mapped[Partner | None] = relationship(
        foreign_keys=[partner_id], lazy="joined"
    )  # 목형·금형 업체


WO_STATUSES = ("waiting", "working", "done", "remake", "cancelled")


class WorkOrder(IdMixin, AuditMixin, Base):
    """작업지시: Job 확정 라우팅 한 줄 = 하나 (번호 = Job 번호 + 라우팅 순번, 11.1).

    일정은 없다. OP01은 인쇄 계획 보드에서 편성하고, OP00 출력은 확정된 인쇄 계획을 따른다.
    Split 뒤(개체 Lot) 작업지시는 M5에서 만든다.
    """

    __tablename__ = "work_order"
    # 번호(code)가 유일하다. Split 뒤 개체 작업지시는 품목마다 라우팅 순번이 겹칠 수 있다.
    __table_args__ = (CheckConstraint(f"status IN {WO_STATUSES}", name="status"),)

    code: Mapped[str] = mapped_column(Text, unique=True)  # SO-…-J01-010 (미결 28)
    job_id: Mapped[int] = mapped_column(ForeignKey("job.id"), index=True)
    piece_lot_id: Mapped[int | None] = mapped_column(ForeignKey("piece_lot.id"), index=True)
    routing_seq: Mapped[int] = mapped_column(Integer)
    process_code: Mapped[str] = mapped_column(ForeignKey("process.code"))
    process_detail_id: Mapped[int | None] = mapped_column(ForeignKey("process_detail.id"))
    is_outsourced: Mapped[bool] = mapped_column(Boolean, default=False)
    partner_id: Mapped[int | None] = mapped_column(ForeignKey("partner.id"))
    planned_qty: Mapped[Decimal] = mapped_column(QTY)  # 투입 시트 (판 수는 OP00)
    unit_code: Mapped[str] = mapped_column(ForeignKey("unit.code"))
    status: Mapped[str] = mapped_column(Text, default="waiting")
    urgent: Mapped[bool] = mapped_column(Boolean, default=False)  # 판 불량 다시 출력 (11.5)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    remake_plates: Mapped[int | None] = mapped_column(Integer)  # 다시 출력하는 판 수 (12/31)
    note: Mapped[str | None] = mapped_column(Text)

    process: Mapped[Process] = relationship(lazy="joined")
    detail: Mapped[ProcessDetail | None] = relationship(lazy="joined")
    partner: Mapped[Partner | None] = relationship(lazy="joined")


PLAN_STATUSES = ("planned", "confirmed", "running", "done")


SHIFTS = ("night", "day")


class WorkPlan(IdMixin, AuditMixin, VersionMixin, Base):
    """작업계획 (12/16): 출력을 뺀 사내 공정 작업지시를 근무조(일자 + 주간/야간)에 배정.

    생산관리가 오늘 야간·내일 주간으로 작성 → 한 번에 확정. 기계·순번은 선택이고,
    생산현장 공정 팀장이 확정된 계획에 기계·순서를 정한다 (예전 인쇄 계획 보드를 대신한다)."""

    __tablename__ = "work_plan"
    __table_args__ = (
        CheckConstraint(f"status IN {PLAN_STATUSES}", name="status"),
        CheckConstraint(f"shift IN {SHIFTS}", name="shift"),
    )

    work_order_id: Mapped[int] = mapped_column(ForeignKey("work_order.id"), unique=True)
    plan_date: Mapped[date] = mapped_column(Date, index=True)
    shift: Mapped[str] = mapped_column(Text, default="day")
    equipment_id: Mapped[int | None] = mapped_column(ForeignKey("equipment.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer, default=0)  # 같은 근무조·기계 안 순서
    status: Mapped[str] = mapped_column(Text, default="planned")
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    work_order: Mapped[WorkOrder] = relationship(lazy="joined")
    equipment: Mapped[Equipment | None] = relationship(lazy="joined")


CHANGE_KINDS = (
    "qty",
    "due",
    "cancel_line",
    "routing_add",
    "routing_update",
    "routing_delete",
    "routing_adjust",
    "wo_outsource",
    "supplement",
    "cancel_order",
    "component_add",
    "component_update",
    "component_delete",
    "revision_swap",
)
CHANGE_STATUSES = ("pending", "approved", "rejected", "withdrawn")


class ChangeRequest(IdMixin, AuditMixin, Base):
    """변경 요청 (12/18 프로세스 잠금): 요청 → 승인하면 그때 반영한다.
    영업 → 생산관리 중 권한자: 수량·납기 변경·라인 취소 (생산 확정한 라인), 공정 추가·변경·삭제
    (생산 중인 품목, 12/18 2차에 없앰). 생산관리 → 영업: 공정 조정 (사내/외주·외주처·세부
    공정·순서), 작업지시 외주 변경 (외주 → 자체 / 업체 변경, 생산 확정된 Job).
    payload = 바꿀 값 (수량, 공정 줄 값). created_by/at = 요청한 사람·때."""

    __tablename__ = "change_request"
    __table_args__ = (
        CheckConstraint(f"kind IN {CHANGE_KINDS}", name="kind"),
        CheckConstraint(f"status IN {CHANGE_STATUSES}", name="status"),
    )

    kind: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, default="pending", index=True)
    order_id: Mapped[int | None] = mapped_column(ForeignKey("sales_order.id"), index=True)
    order_line_id: Mapped[int | None] = mapped_column(ForeignKey("sales_order_line.id"))
    item_id: Mapped[int | None] = mapped_column(ForeignKey("item.id"), index=True)
    routing_line_id: Mapped[int | None] = mapped_column(BigInteger)  # 삭제될 수 있어 FK 없음
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    summary: Mapped[str] = mapped_column(Text)  # "수량 1,000 → 1,200" 같은 한 줄
    reason: Mapped[str | None] = mapped_column(Text)
    decided_by: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_note: Mapped[str | None] = mapped_column(Text)
    result: Mapped[str | None] = mapped_column(Text)  # 반영하며 나온 안내 (Job 재계산 등)

    order: Mapped[SalesOrder | None] = relationship(lazy="joined")
    order_line: Mapped[SalesOrderLine | None] = relationship(lazy="joined")
    item: Mapped[Item | None] = relationship(lazy="joined")


# 상태가 바뀌면 진행 기록에 저절로 한 줄 (12/15)
from app.domain.production import rules as _rules  # noqa: E402

track_status("job", _rules.JOB_STATUS)
track_status("work_order", _rules.WO_STATUS)  # 12/21: 문서 조회 이력용
track_status("prep_task", _rules.PREP_STATUS)
