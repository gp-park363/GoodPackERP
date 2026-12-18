"""포털관리자 역할 (12/18): 포털(협력사) 계정 전체 생성·변경 관리. 내부 계정·역할 정의는 못 한다.

Revision ID: e5f7b9d1c3a6
Revises: d4e6a8c0b2f5
Create Date: 2026-12-19 04:00:00

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'e5f7b9d1c3a6'
down_revision: Union[str, Sequence[str], None] = 'd4e6a8c0b2f5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "INSERT INTO role (code, name, scope, description, sort_order, is_active) VALUES "
        "('portal_admin', '포털관리자', 'erp', "
        "'포털(협력사) 계정 전체 생성·정보 변경·포털 역할·비밀번호 초기화·사용 중지', 88, true) "
        "ON CONFLICT DO NOTHING"
    )
    op.execute(
        "INSERT INTO role_permission (role_code, permission) "
        "VALUES ('portal_admin', 'admin.portal_users') ON CONFLICT DO NOTHING"
    )


def downgrade() -> None:
    op.execute("DELETE FROM user_role WHERE role_code = 'portal_admin'")
    op.execute("DELETE FROM role_permission WHERE role_code = 'portal_admin'")
    op.execute("DELETE FROM role WHERE code = 'portal_admin'")
