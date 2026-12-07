"""job status cancelled (수주 취소 → Job 취소)

Revision ID: c3a9e1d47b20
Revises: b2057118e69f
Create Date: 2026-12-07 14:00:00

"""
from typing import Sequence, Union

from alembic import op


revision: str = 'c3a9e1d47b20'
down_revision: Union[str, Sequence[str], None] = 'b2057118e69f'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OLD = "('created', 'preparing', 'ready', 'running', 'hold', 'split', 'closed')"
NEW = "('created', 'preparing', 'ready', 'running', 'hold', 'split', 'closed', 'cancelled')"


def upgrade() -> None:
    op.drop_constraint('status', 'job', type_='check')
    op.create_check_constraint('status', 'job', f"status IN {NEW}")


def downgrade() -> None:
    # 취소된 Job은 되돌릴 상태가 없어 보류로 둔다
    op.execute("UPDATE job SET status = 'hold' WHERE status = 'cancelled'")
    op.drop_constraint('status', 'job', type_='check')
    op.create_check_constraint('status', 'job', f"status IN {OLD}")
