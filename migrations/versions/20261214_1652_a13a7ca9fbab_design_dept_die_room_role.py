"""design dept die room role

Revision ID: a13a7ca9fbab
Revises: ae19246372b9
Create Date: 2026-12-14 16:52:20.584256

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a13a7ca9fbab'
down_revision: Union[str, Sequence[str], None] = 'ae19246372b9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


DIE_ROOM = [
    "masterdata.view",
    "sales.view",
    "production.job.view",
    "masterdata.layout.edit",
    "masterdata.asset.edit",
    "masterdata.blank.confirm",
    "production.die.order",
    "production.prep.edit",
]


def upgrade() -> None:
    """디자인부 업무 (12/14): 디자인실·목형실·출력실. 목형실 역할, 칼사이즈 확정 권한 분리."""
    op.execute("UPDATE role SET name = '디자인부 디자인실' WHERE code = 'design'")
    op.execute(
        "INSERT INTO role (code, name, scope, description, sort_order, is_active) VALUES "
        "('design_die', '디자인부 목형실', 'erp', '합판 구성·칼사이즈 확정·목형 발주·목형 대장', "
        "24, true) ON CONFLICT (code) DO NOTHING"
    )
    for perm in DIE_ROOM:
        op.execute(
            "INSERT INTO role_permission (role_code, permission) "
            f"SELECT 'design_die', '{perm}' WHERE 'design_die' IN (SELECT code FROM role) "
            "ON CONFLICT DO NOTHING"
        )
    # 지금 디자인 역할 사용자는 그대로 쓸 수 있게 칼사이즈 확정도 준다 (나누면 역할·권한 화면에서 뺀다)
    op.execute(
        "INSERT INTO role_permission (role_code, permission) "
        "SELECT 'design', 'masterdata.blank.confirm' WHERE 'design' IN (SELECT code FROM role) "
        "ON CONFLICT DO NOTHING"
    )


def downgrade() -> None:
    op.execute("DELETE FROM role_permission WHERE permission = 'masterdata.blank.confirm'")
    op.execute("DELETE FROM user_role WHERE role_code = 'design_die'")
    op.execute("DELETE FROM role_permission WHERE role_code = 'design_die'")
    op.execute("DELETE FROM role WHERE code = 'design_die'")
    op.execute("UPDATE role SET name = '디자인' WHERE code = 'design'")
