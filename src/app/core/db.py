"""DB 엔진·세션·공통 컬럼. 동기 SQLAlchemy + psycopg 3 (개발 계획 2.2, 4.1)."""

from collections.abc import Iterator
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Identity,
    Integer,
    MetaData,
    create_engine,
    event,
    func,
)
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    declared_attr,
    mapped_column,
    sessionmaker,
)

from app.core.config import get_settings
from app.core.context import current_actor

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class IdMixin:
    """기본 키: BIGINT GENERATED ALWAYS AS IDENTITY. 테이블 간 연결은 이 내부 ID로만 한다."""

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class AuditMixin(TimestampMixin):
    """created_at/by, updated_at/by. *_by는 저장 시 현재 사용자(app_user)로 자동 채운다."""

    @declared_attr
    def created_by(cls) -> Mapped[int | None]:
        return mapped_column(BigInteger, ForeignKey("app_user.id"))

    @declared_attr
    def updated_by(cls) -> Mapped[int | None]:
        return mapped_column(BigInteger, ForeignKey("app_user.id"))


class VersionMixin:
    """낙관적 잠금 (개발 계획 3.4). 충돌하면 StaleDataError → ConflictError 화면 처리."""

    row_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    @declared_attr.directive
    def __mapper_args__(cls) -> dict[str, Any]:
        return {"version_id_col": cls.row_version}  # type: ignore[attr-defined]


@event.listens_for(Session, "before_flush")
def _fill_audit_columns(session: Session, _ctx: Any, _instances: Any) -> None:
    user_id = current_actor().user_id
    for obj in session.new:
        if isinstance(obj, AuditMixin):
            obj.created_by = obj.created_by or user_id
            obj.updated_by = obj.updated_by or user_id
    for obj in session.dirty:
        if isinstance(obj, AuditMixin) and session.is_modified(obj):
            obj.updated_by = user_id


engine = create_engine(get_settings().database_url, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_db() -> Iterator[Session]:
    """요청당 세션·트랜잭션 하나. 성공 시 커밋, 예외 시 전체 롤백.

    라우터에서는 web.shared.deps.DB 로 쓴다 (응답 전 커밋).
    """
    with SessionLocal() as session:
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
