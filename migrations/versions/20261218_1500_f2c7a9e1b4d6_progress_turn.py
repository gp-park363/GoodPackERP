"""진행 현황 차례 기억 (12/18): 단계가 넘어가면 다음 담당에게 알리려고 지난 차례를 둔다

Revision ID: f2c7a9e1b4d6
Revises: e4a9c1f7b3d2
Create Date: 2026-12-18 15:00:00

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'f2c7a9e1b4d6'
down_revision: Union[str, Sequence[str], None] = 'e4a9c1f7b3d2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "progress_turn",
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("turns", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("key", name=op.f("pk_progress_turn")),
    )


def downgrade() -> None:
    op.drop_table("progress_turn")
