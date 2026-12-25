"""기준 파렛트 (12/25 포장단위): 품목에 기준 파렛트(pallet_type) 칸을 더한다.

결속단위(EA/속)·파레트 적재수(속)는 포장단위 「박스당 N개 · 파렛트당 N박스」로 이름만 바꾼다
(칸은 그대로 bundle_qty·pallet_bundles). 마지막 공정 포장 정보에서 기준 파렛트를 먼저 골라 둔다.

Revision ID: a8d4f1c6e2b9
Revises: f2a6c9e4b7d8
Create Date: 2026-12-25 23:00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a8d4f1c6e2b9"
down_revision: Union[str, Sequence[str], None] = "f2a6c9e4b7d8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "item",
        sa.Column(
            "base_pallet_id",
            sa.BigInteger(),
            sa.ForeignKey("pallet_type.id", name="fk_item_base_pallet_id_pallet_type"),
        ),
    )


def downgrade() -> None:
    op.drop_column("item", "base_pallet_id")
