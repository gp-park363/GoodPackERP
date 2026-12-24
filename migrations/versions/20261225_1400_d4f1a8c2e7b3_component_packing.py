"""구성품 포장 방식 (12/24 결정 4, 12/25 개발): 공정 투입 / 별도 포장

- product_component.packing: input 공정 투입(고른 완제품 공정에 넣어 같이 포장, 지금까지 방식) /
  separate 별도 포장(공정에 넣지 않음. 자체 생산 구성품은 탈지 뒤 따로 포장, 구매 부속품은
  출하에서 같이 포장. 둘 다 완제품을 출하할 때 재고를 차감)
- input_process_code(결합 공정)는 공정 투입일 때만. 지금 줄은 모두 공정 투입

Revision ID: d4f1a8c2e7b3
Revises: c8e2a4f6b1d3
Create Date: 2026-12-25 14:00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d4f1a8c2e7b3"
down_revision: Union[str, Sequence[str], None] = "c8e2a4f6b1d3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "product_component",
        sa.Column("packing", sa.Text(), nullable=False, server_default="input"),
    )
    op.alter_column("product_component", "input_process_code", nullable=True)
    op.create_check_constraint(
        "packing", "product_component", "packing IN ('input','separate')"
    )
    op.create_check_constraint(
        "packing_process",
        "product_component",
        "(packing = 'input') = (input_process_code IS NOT NULL)",
    )


def downgrade() -> None:
    op.drop_constraint("ck_product_component_packing_process", "product_component", type_="check")
    op.drop_constraint("ck_product_component_packing", "product_component", type_="check")
    op.execute(
        "UPDATE product_component SET input_process_code = 'OP10' WHERE input_process_code IS NULL"
    )
    op.alter_column("product_component", "input_process_code", nullable=False)
    op.drop_column("product_component", "packing")
