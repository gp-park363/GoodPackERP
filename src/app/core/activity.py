"""진행 기록 (12/15): 견적·디자인 의뢰·디자인·고객 발주·Job·발주
등 문서마다 '시간·작성자·내용' 한 줄씩.

- audit_log는 시스템 변경 이력(무엇이 어떻게 바뀌었나, 전후 값),
  activity_log는 사람이 읽는 진행 기록(메모·상태 변경·컨펌, 파일 첨부)이다.
- 문서 모델에 ActivityMixin을 붙이면 `.logs`(최근 것부터)가 생긴다.
- track_status(테이블, 상태 이름표)로 등록한 문서는 status가 바뀔 때 저절로 한 줄 남는다.
  ActivityMixin이 없는 것(고객 발주 라인·작업지시·준비 작업·판 구성·정산서, 12/21)은 부서 화면에
  보이지 않고 관리 › 문서 조회의 이력에만 나온다.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Index,
    Text,
    and_,
    event,
    inspect,
)
from sqlalchemy.orm import Mapped, Session, declared_attr, foreign, mapped_column, relationship

from app.core.auth.models import AppUser
from app.core.context import current_actor
from app.core.db import AuditMixin, Base, IdMixin
from app.core.errors import BusinessError
from app.core.files import FileObject

KINDS = {"note": "메모", "status": "상태", "confirm": "컨펌"}


class ActivityLog(IdMixin, AuditMixin, Base):
    """진행 기록 한 줄. 누가·언제는 created_by·created_at."""

    __tablename__ = "activity_log"
    __table_args__ = (
        CheckConstraint("kind IN ('note','status','confirm')", name="kind"),
        Index("ix_activity_log_entity", "entity", "entity_id"),
    )

    entity: Mapped[str] = mapped_column(Text)  # 문서 테이블 이름 (quote, design, sales_order …)
    entity_id: Mapped[int] = mapped_column(BigInteger)
    kind: Mapped[str] = mapped_column(Text, default="note")
    content: Mapped[str] = mapped_column(Text)
    file_id: Mapped[int | None] = mapped_column(ForeignKey("file_object.id"))

    file: Mapped[FileObject | None] = relationship(lazy="joined")
    author: Mapped[AppUser | None] = relationship(
        AppUser,
        primaryjoin=lambda: AppUser.id == foreign(ActivityLog.created_by),
        viewonly=True,
        lazy="joined",
    )


class ActivityMixin:
    """문서 모델에 진행 기록(.logs, 최근 것부터)을 붙인다. 쓰기는 activity.add."""

    @declared_attr
    def logs(cls) -> Mapped[list[ActivityLog]]:
        table = cls.__tablename__  # type: ignore[attr-defined]
        return relationship(
            ActivityLog,
            primaryjoin=lambda: and_(
                ActivityLog.entity == table,
                foreign(ActivityLog.entity_id) == cls.id,  # type: ignore[attr-defined]
            ),
            order_by=ActivityLog.id.desc(),
            viewonly=True,
            lazy="select",
        )


STATUS_LABELS: dict[str, dict[str, str]] = {}
STATUS_PREFIX = "상태: "


def track_status(table: str, labels: dict[str, str]) -> None:
    """이 문서의 status가 바뀌면 '상태: 이전 → 다음'을 저절로 남긴다."""
    STATUS_LABELS[table] = labels


def add(
    db: Session,
    obj: Any,
    content: str,
    *,
    kind: str = "note",
    file: FileObject | None = None,
) -> ActivityLog:
    """진행 기록 한 줄을 남긴다. 내용이 비면 파일이라도 있어야 한다."""
    content = (content or "").strip()
    if not content and file is None:
        raise BusinessError("기록할 내용을 넣어 주세요.")
    if kind not in KINDS:
        raise BusinessError("기록 종류를 다시 골라 주세요.")
    log = ActivityLog(
        entity=obj.__tablename__,
        entity_id=obj.id,
        kind=kind,
        content=content or "파일",
        file_id=file.id if file else None,
    )
    db.add(log)
    db.flush()
    db.expire(obj, ["logs"])
    return log


def file_ids(obj: Any) -> set[int]:
    return {lg.file_id for lg in obj.logs if lg.file_id}


@event.listens_for(Session, "before_flush")
def _status_logs(session: Session, _ctx: Any, _instances: Any) -> None:
    user_id = current_actor().user_id
    for obj in list(session.dirty):
        labels = STATUS_LABELS.get(getattr(obj, "__tablename__", ""))
        if labels is None:
            continue
        hist = inspect(obj).attrs.status.history
        if not hist.added or not hist.deleted or hist.added[0] == hist.deleted[0]:
            continue
        old, new = hist.deleted[0], hist.added[0]
        session.add(
            ActivityLog(
                entity=obj.__tablename__,  # type: ignore[attr-defined]
                entity_id=obj.id,  # type: ignore[attr-defined]
                kind="status",
                content=f"{STATUS_PREFIX}{labels.get(old, old)} → {labels.get(new, new)}",
                created_by=user_id,
                updated_by=user_id,
            )
        )
        if "logs" in obj.__dict__:
            session.expire(obj, ["logs"])
