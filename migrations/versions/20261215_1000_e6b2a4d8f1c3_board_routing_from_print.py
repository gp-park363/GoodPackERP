"""원단만은 인쇄부터 (12/15): 소부 없이 인쇄 → (코팅·후가공) → 톰슨 → 탈지 → 접착 → 포장.

Revision ID: e6b2a4d8f1c3
Revises: d5a1f3c9e7b2
Create Date: 2026-12-15 10:00:00
"""

from alembic import op

revision = "e6b2a4d8f1c3"
down_revision = "d5a1f3c9e7b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "UPDATE routing_template SET steps = 'OP01>OP02>OP03>OP05>OP06>OP07>OP08' "
        "WHERE production_type = 'board'"
    )


def downgrade() -> None:
    op.execute(
        "UPDATE routing_template SET steps = 'OP00>OP01>OP02>OP03>OP05>OP06>OP07>OP08' "
        "WHERE production_type = 'board'"
    )
