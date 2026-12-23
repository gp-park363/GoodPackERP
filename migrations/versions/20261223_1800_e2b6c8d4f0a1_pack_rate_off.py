"""포장은 단가에 넣지 않는다 (12/23): 포장(OP08) 공정 단가를 사용 안 함으로.

Revision ID: e2b6c8d4f0a1
Revises: d7e1a3c5b9f4
Create Date: 2026-12-23 18:00:00

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'e2b6c8d4f0a1'
down_revision: Union[str, Sequence[str], None] = 'd7e1a3c5b9f4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("UPDATE process_rate SET is_active = false WHERE process_code = 'OP08'")


def downgrade() -> None:
    op.execute("UPDATE process_rate SET is_active = true WHERE process_code = 'OP08'")
