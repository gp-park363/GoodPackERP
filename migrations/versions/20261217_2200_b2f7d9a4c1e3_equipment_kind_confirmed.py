"""설비 구분 확정 (12/17): 기본안을 그대로 확정

PL 소부기 · PR 인쇄기 · CT 코팅기 · PF 후가공기 · LM 합지기 · DC 톰슨기 · ST 탈지기 ·
GL 접착기 · PK 포장기 · ET 기타. 설비 ID 앞 2자리.

Revision ID: b2f7d9a4c1e3
Revises: a6c3e8d2f5b9
Create Date: 2026-12-17 22:00:00

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'b2f7d9a4c1e3'
down_revision: Union[str, Sequence[str], None] = 'a6c3e8d2f5b9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "UPDATE code_value SET note = '12/17 확정' "
        "WHERE type = 'equipment_kind' AND note = '12/17 기본안 (회사 확인 필요)'"
    )


def downgrade() -> None:
    op.execute(
        "UPDATE code_value SET note = '12/17 기본안 (회사 확인 필요)' "
        "WHERE type = 'equipment_kind' AND note = '12/17 확정'"
    )
