"""원지·원단 발주 관리를 영업으로 (12/14): 권한 purchase.sheet.order, 영업 역할에 준다.

Revision ID: c4d8e2a7b1f3
Revises: b7e2c4d1f0a9
Create Date: 2026-12-14 21:00:00
"""

from alembic import op

revision = "c4d8e2a7b1f3"
down_revision = "b7e2c4d1f0a9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "INSERT INTO role_permission (role_code, permission) "
        "SELECT 'sales', 'purchase.sheet.order' WHERE 'sales' IN (SELECT code FROM role) "
        "ON CONFLICT DO NOTHING"
    )


def downgrade() -> None:
    op.execute("DELETE FROM role_permission WHERE permission = 'purchase.sheet.order'")
