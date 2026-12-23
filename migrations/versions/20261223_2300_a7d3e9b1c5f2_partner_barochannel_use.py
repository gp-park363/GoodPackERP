"""협력사 계정의 바로채널 사용 여부 (12/23): 켠 계정만 포털에 바로채널 바로가기.

Revision ID: a7d3e9b1c5f2
Revises: f4a8c2e6b0d3
Create Date: 2026-12-23 23:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a7d3e9b1c5f2'
down_revision: Union[str, Sequence[str], None] = 'f4a8c2e6b0d3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'app_user',
        sa.Column('barochannel_use', sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('app_user', 'barochannel_use')
