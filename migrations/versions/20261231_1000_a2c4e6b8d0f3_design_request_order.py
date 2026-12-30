"""디자인 의뢰 ← 발주서 (12/31, 4-1): 발주서 확정 때 만든 디자인 의뢰

Revision ID: a2c4e6b8d0f3
Revises: f1b3d5a7c9e2
Create Date: 2026-12-31 10:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a2c4e6b8d0f3"
down_revision: str | Sequence[str] | None = "f1b3d5a7c9e2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("design_request", sa.Column("order_id", sa.BigInteger(), nullable=True))
    op.create_foreign_key(
        op.f("fk_design_request_order_id_sales_order"),
        "design_request",
        "sales_order",
        ["order_id"],
        ["id"],
    )
    op.create_index(op.f("ix_design_request_order_id"), "design_request", ["order_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_design_request_order_id"), table_name="design_request")
    op.drop_constraint(
        op.f("fk_design_request_order_id_sales_order"), "design_request", type_="foreignkey"
    )
    op.drop_column("design_request", "order_id")
