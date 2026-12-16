"""기준정보 관리자 역할 (12/16)

Revision ID: b3e1f7a9c2d4
Revises: 9656db1c29f4
Create Date: 2026-12-16 15:00:00

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'b3e1f7a9c2d4'
down_revision: Union[str, Sequence[str], None] = '9656db1c29f4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """기준정보 관리자: 기준정보 권한 전체(masterdata.*). 새 기준정보 권한도 따로 주지 않아도 받는다.

    시스템 관리자(*)와 달리 사용자·역할·운영 설정 권한은 없다.
    """
    op.execute(
        "INSERT INTO role (code, name, scope, description, sort_order, is_active) VALUES "
        "('masterdata_admin', '기준정보 관리자', 'erp', "
        "'기준정보 전체 조회·등록·수정·확정 (사용자·역할·운영 설정은 제외)', 85, true) "
        "ON CONFLICT (code) DO NOTHING"
    )
    op.execute(
        "INSERT INTO role_permission (role_code, permission) "
        "SELECT 'masterdata_admin', 'masterdata.*' WHERE 'masterdata_admin' IN (SELECT code FROM role) "
        "ON CONFLICT DO NOTHING"
    )


def downgrade() -> None:
    op.execute("DELETE FROM user_role WHERE role_code = 'masterdata_admin'")
    op.execute("DELETE FROM role_permission WHERE role_code = 'masterdata_admin'")
    op.execute("DELETE FROM role WHERE code = 'masterdata_admin'")
