"""견적 단계 진행 (12/15): 견적의 수량 구간 기본값 (① 고객 단계에서 넣고, 제품을 넣을 때 쓴다).

Revision ID: b3e7d1f9c6a2
Revises: a8d4c6f0b3e5
Create Date: 2026-12-15 18:00:00
"""

import sqlalchemy as sa
from alembic import op

revision = "b3e7d1f9c6a2"
down_revision = "a8d4c6f0b3e5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("quote", sa.Column("default_tiers", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("quote", "default_tiers")
