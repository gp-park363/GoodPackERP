"""탈지(OP06)·포장(OP08)도 외주 가능 (12/15). 사내도 그대로 된다.

Revision ID: f7c3b5e9a2d4
Revises: e6b2a4d8f1c3
Create Date: 2026-12-15 14:00:00
"""

from alembic import op

revision = "f7c3b5e9a2d4"
down_revision = "e6b2a4d8f1c3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("UPDATE process SET outsourcable = true WHERE code IN ('OP06', 'OP08')")


def downgrade() -> None:
    op.execute("UPDATE process SET outsourcable = false WHERE code IN ('OP06', 'OP08')")
