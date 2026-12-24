"""감사 로그 (개발 계획 4.1).

- 모든 테이블: created_at/by, updated_at/by (AuditMixin, 자동 기록)
- 포털 입력·대리 입력·파일 다운로드·설정 변경 등 추적이 필요한 동작: audit_log
- 주요 문서의 변경 전후 이력(*_history)은 모듈별로 만든다. snapshot()을 같이 쓴다.
"""

from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any

from sqlalchemy import BigInteger, Boolean, DateTime, Index, Text, func, inspect
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.core.context import current_actor
from app.core.db import Base, IdMixin


class AuditLog(IdMixin, Base):
    __tablename__ = "audit_log"
    __table_args__ = (Index("ix_audit_log_entity", "entity", "entity_id"),)

    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    actor_user_id: Mapped[int | None] = mapped_column(BigInteger)
    actor_partner_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    is_proxy: Mapped[bool] = mapped_column(Boolean, default=False)
    ip: Mapped[str | None] = mapped_column(Text)
    action: Mapped[str] = mapped_column(Text)  # 예: create, update, confirm, cancel, download
    entity: Mapped[str] = mapped_column(Text)  # 예: purchase_order
    entity_id: Mapped[int | None] = mapped_column(BigInteger)
    summary: Mapped[str | None] = mapped_column(Text)
    before: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


def _jsonable(v: Any) -> Any:
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, datetime | date):
        return v.isoformat()
    if isinstance(v, Enum):
        return v.value
    return v


jsonable = _jsonable


def snapshot(obj: Any, exclude: set[str] | None = None) -> dict[str, Any]:
    """ORM 객체의 컬럼 값을 JSON 저장용 dict로 만든다."""
    exclude = exclude or set()
    return {
        c.key: _jsonable(getattr(obj, c.key))
        for c in inspect(obj).mapper.column_attrs
        if c.key not in exclude
    }


def diff(before: dict[str, Any], after: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """바뀐 키만 남긴다."""
    keys = {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)}
    return {k: before.get(k) for k in keys}, {k: after.get(k) for k in keys}


def record(
    db: Session,
    action: str,
    entity: str,
    entity_id: int | None = None,
    *,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    summary: str | None = None,
) -> AuditLog:
    actor = current_actor()
    if before is not None and after is not None:
        before, after = diff(before, after)
    log = AuditLog(
        actor_user_id=actor.user_id,
        actor_partner_id=actor.partner_id,
        is_proxy=actor.is_proxy,
        ip=actor.ip,
        action=action,
        entity=entity,
        entity_id=entity_id,
        summary=summary,
        before=before,
        after=after,
    )
    db.add(log)
    return log
