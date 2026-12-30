"""견적 안 운송비 (12/30)

- quote_option.freight: 안 운송비 (원, 수량 구간마다 한 번). 처음 값은 설정 sales.quote_freight
- quote_option_tier.freight_cost: 안 박스 × 수량 구간의 운송비 몫 (배부 비율)
- 여분 시트는 견적에서 뺌: 견적 안 spare_sheets = 0 (생산에서 정함)
- 준비비는 별도 청구로: 견적 안 박스의 청구 방식을 모두 separate로

Revision ID: c7e9a1b3d5f8
Revises: b6d8f0a2c4e7
Create Date: 2026-12-30 15:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c7e9a1b3d5f8"
down_revision: str | Sequence[str] | None = "b6d8f0a2c4e7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MONEY = sa.Numeric(14, 0)


def upgrade() -> None:
    op.add_column("quote_option", sa.Column("freight", MONEY, nullable=False, server_default="0"))
    op.add_column(
        "quote_option_tier", sa.Column("freight_cost", MONEY, nullable=False, server_default="0")
    )
    op.execute("UPDATE quote_option_box SET prep_billing = 'separate'")
    op.execute("UPDATE quote_option SET spare_sheets = 0")


def downgrade() -> None:
    op.drop_column("quote_option_tier", "freight_cost")
    op.drop_column("quote_option", "freight")
