"""발주서 줄 ← 견적 안 박스 (12/31, 3a): 견적에서 온 줄은 수량·단가를 견적에서 고친다

Revision ID: f1b3d5a7c9e2
Revises: e9a1c3d5f7b2
Create Date: 2026-12-31 09:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f1b3d5a7c9e2"
down_revision: str | Sequence[str] | None = "e9a1c3d5f7b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("sales_order_line", sa.Column("option_box_id", sa.BigInteger(), nullable=True))
    op.create_foreign_key(
        op.f("fk_sales_order_line_option_box_id_quote_option_box"),
        "sales_order_line",
        "quote_option_box",
        ["option_box_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        op.f("ix_sales_order_line_option_box_id"), "sales_order_line", ["option_box_id"]
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_sales_order_line_option_box_id"), table_name="sales_order_line")
    op.drop_constraint(
        op.f("fk_sales_order_line_option_box_id_quote_option_box"),
        "sales_order_line",
        type_="foreignkey",
    )
    op.drop_column("sales_order_line", "option_box_id")
