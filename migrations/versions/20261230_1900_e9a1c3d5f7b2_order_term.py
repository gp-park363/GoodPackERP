"""용어 (12/30): 사내에서는 수주 → 고객 발주. 역할 설명 문구만 바꾼다

Revision ID: e9a1c3d5f7b2
Revises: d8f0b2c4e6a9
Create Date: 2026-12-30 19:00
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e9a1c3d5f7b2"
down_revision: str | Sequence[str] | None = "d8f0b2c4e6a9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "UPDATE role SET description = replace(description, '수주', '고객 발주') "
        "WHERE description LIKE '%수주%'"
    )


def downgrade() -> None:
    op.execute(
        "UPDATE role SET description = replace(description, '고객 발주', '수주') "
        "WHERE description LIKE '%고객 발주%'"
    )
