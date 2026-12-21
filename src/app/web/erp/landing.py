"""로그인 뒤 첫 화면 (12/18 진행 현황, 12/21 휴대폰으로 들어온 현장 사용자는 실적 입력)."""

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.auth.models import Role, UserRole
from app.web.shared.device import is_phone

FLOOR_ROLES = ("floor", "floor_lead")  # 생산현장, 생산현장리더


def landing(request: Request, db: Session, user_id: int) -> str:
    if is_phone(request) and db.scalar(
        select(UserRole.role_code)
        .join(Role, Role.code == UserRole.role_code)
        .where(
            UserRole.user_id == user_id,
            Role.code.in_(FLOOR_ROLES),
            Role.is_active.is_(True),
        )
        .limit(1)
    ):
        return "/mes"
    return "/progress"
