"""사용자·역할·세션 테이블.

내부 사용자와 협력사 사용자를 한 테이블(app_user)에 둔다. created_by·감사 로그가 같은 ID를 쓰고,
대리 입력(우리 담당자가 협력사 화면 사용)도 같은 방식으로 기록된다.
"""

from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    Text,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.db import AuditMixin, Base, IdMixin


class AppUser(IdMixin, AuditMixin, Base):
    __tablename__ = "app_user"
    __table_args__ = (
        CheckConstraint("kind IN ('internal','partner')", name="kind"),
        CheckConstraint(
            "(kind = 'partner') = (partner_id IS NOT NULL)", name="partner_id_for_partner"
        ),
    )

    login: Mapped[str] = mapped_column(Text, unique=True)  # 소문자로 저장
    name: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)  # internal: 내부 ERP, partner: 협력사 포털
    partner_id: Mapped[int | None] = mapped_column(ForeignKey("partner.id"), index=True)
    password_hash: Mapped[str] = mapped_column(Text)
    # 관리자가 비밀번호를 정해 준 계정: 본인이 바꾸기 전에는 내 정보 화면만 쓴다 (12/21)
    must_change_password: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    phone: Mapped[str | None] = mapped_column(Text)  # 포털 휴대폰 인증 여부는 T3 결정
    email: Mapped[str | None] = mapped_column(Text)
    employee_no: Mapped[str | None] = mapped_column(Text, unique=True)  # 태블릿 사원증 스캔
    barochannel_id: Mapped[str | None] = mapped_column(Text)  # 바로채널 계정 (D4)
    # 협력사 계정의 바로채널 사용 여부 (12/23): 켠 계정만 포털에 바로가기. 내부 계정은 늘 보인다
    barochannel_use: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )
    # 부서 (12/23, 내부 계정): admin.DEPARTMENTS 중 하나. 표시·찾기용, 권한은 역할로
    department: Mapped[str | None] = mapped_column(Text)
    # 담당 공정 (12/16, 생산현장 공정 팀장): "OP01, OP05". 기계 배정은 이 공정만
    process_codes: Mapped[str | None] = mapped_column(Text)

    failed_login_count: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    roles: Mapped[list[UserRole]] = relationship(
        cascade="all, delete-orphan", foreign_keys="UserRole.user_id"
    )


class Role(AuditMixin, Base):
    """역할. 목록은 T6 결정(12/18), 상세 권한은 M6에서 확정한다. 데이터이므로 추가·변경 가능."""

    __tablename__ = "role"
    __table_args__ = (CheckConstraint("scope IN ('erp','portal')", name="scope"),)

    code: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    scope: Mapped[str] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class RolePermission(AuditMixin, Base):
    __tablename__ = "role_permission"

    role_code: Mapped[str] = mapped_column(ForeignKey("role.code"), primary_key=True)
    permission: Mapped[str] = mapped_column(Text, primary_key=True)  # 패턴 허용 (permissions.py)


class UserRole(AuditMixin, Base):
    __tablename__ = "user_role"

    user_id: Mapped[int] = mapped_column(ForeignKey("app_user.id"), primary_key=True)
    role_code: Mapped[str] = mapped_column(ForeignKey("role.code"), primary_key=True)


class UserSession(IdMixin, Base):
    """서버 세션. 쿠키에는 임의 토큰만 두고, DB에는 그 해시를 저장한다."""

    __tablename__ = "user_session"
    __table_args__ = (CheckConstraint("app IN ('erp','portal')", name="app"),)

    token_hash: Mapped[str] = mapped_column(Text, unique=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("app_user.id"), index=True)
    app: Mapped[str] = mapped_column(Text)
    csrf_token: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))  # 최대 유지 시각
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ip: Mapped[str | None] = mapped_column(Text)
    user_agent: Mapped[str | None] = mapped_column(Text)
