"""디자인 의뢰 중복 막기 (12/15): 견적 하나에 진행 중 의뢰는 하나.

Revision ID: f994dcbf7ac0
Revises: b3e7d1f9c6a2
Create Date: 2026-12-15 19:00:00
"""

import sqlalchemy as sa
from alembic import op

revision = "f994dcbf7ac0"
down_revision = "b3e7d1f9c6a2"
branch_labels = None
depends_on = None

ACTIVE = sa.text("quote_id IS NOT NULL AND status IN ('draft','submitted','accepted','returned')")


def upgrade() -> None:
    op.create_index(
        "uq_design_request_quote_active",
        "design_request",
        ["quote_id"],
        unique=True,
        postgresql_where=ACTIVE,
    )


def downgrade() -> None:
    op.drop_index("uq_design_request_quote_active", table_name="design_request")
