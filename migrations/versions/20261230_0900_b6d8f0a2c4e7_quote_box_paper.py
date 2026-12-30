"""견적 박스 원지·원단 고르기 (12/30): 종이재질 글 칸 → 원지·원단 고르기 두 칸

- quote_box.paper_item_id (원지, 분류 P) · board_item_id (원단, 분류 S)
- item.paper_spec 없앰 (a5c7에서 만든 글 칸, 배포 전)

Revision ID: b6d8f0a2c4e7
Revises: a5c7e9b1d3f6
Create Date: 2026-12-30 09:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b6d8f0a2c4e7"
down_revision: str | Sequence[str] | None = "a5c7e9b1d3f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("quote_box", sa.Column("paper_item_id", sa.BigInteger(), nullable=True))
    op.add_column("quote_box", sa.Column("board_item_id", sa.BigInteger(), nullable=True))
    op.create_foreign_key(
        op.f("fk_quote_box_paper_item_id_item"), "quote_box", "item", ["paper_item_id"], ["id"]
    )
    op.create_foreign_key(
        op.f("fk_quote_box_board_item_id_item"), "quote_box", "item", ["board_item_id"], ["id"]
    )
    op.drop_column("item", "paper_spec")


def downgrade() -> None:
    op.add_column("item", sa.Column("paper_spec", sa.Text(), nullable=True))
    op.drop_constraint(op.f("fk_quote_box_board_item_id_item"), "quote_box", type_="foreignkey")
    op.drop_constraint(op.f("fk_quote_box_paper_item_id_item"), "quote_box", type_="foreignkey")
    op.drop_column("quote_box", "board_item_id")
    op.drop_column("quote_box", "paper_item_id")
