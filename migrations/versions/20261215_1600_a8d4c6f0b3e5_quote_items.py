"""견적품 (12/15, 변경 검토 3.9): 품목 상태 quote(코드는 임시, 수주 1차 확정 때 붙음),
견적에서 만든 합판 구성의 코드 대기(code_pending, 목형실 확정 때 붙음),
합판 줄의 부속품 표시(is_accessory: 배부 0, 몫은 본체로).

Revision ID: a8d4c6f0b3e5
Revises: f7c3b5e9a2d4
Create Date: 2026-12-15 16:00:00
"""

import sqlalchemy as sa
from alembic import op

revision = "a8d4c6f0b3e5"
down_revision = "f7c3b5e9a2d4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint(op.f("ck_item_status"), "item", type_="check")
    op.create_check_constraint(
        op.f("ck_item_status"), "item", "status IN ('quote','draft','confirmed')"
    )
    op.add_column(
        "layout",
        sa.Column("code_pending", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "layout",
        sa.Column("quote_id", sa.BigInteger(), nullable=True),
    )
    op.create_foreign_key("fk_layout_quote_id_quote", "layout", "quote", ["quote_id"], ["id"])
    op.add_column(
        "layout_line",
        sa.Column("is_accessory", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("layout_line", "is_accessory")
    op.drop_constraint("fk_layout_quote_id_quote", "layout", type_="foreignkey")
    op.drop_column("layout", "quote_id")
    op.drop_column("layout", "code_pending")
    op.drop_constraint(op.f("ck_item_status"), "item", type_="check")
    op.create_check_constraint(op.f("ck_item_status"), "item", "status IN ('draft','confirmed')")
