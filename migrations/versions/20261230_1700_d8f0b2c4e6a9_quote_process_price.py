"""견적 안 공정 단가 (12/30): 공정 칸에서 단가를 바꿀 수 있게

- quote_option_process.unit_price: 비우면 공정단가표 단가

Revision ID: d8f0b2c4e6a9
Revises: c7e9a1b3d5f8
Create Date: 2026-12-30 17:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d8f0b2c4e6a9"
down_revision: str | Sequence[str] | None = "c7e9a1b3d5f8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("quote_option_process", sa.Column("unit_price", sa.Numeric(14, 4)))


def downgrade() -> None:
    op.drop_column("quote_option_process", "unit_price")
