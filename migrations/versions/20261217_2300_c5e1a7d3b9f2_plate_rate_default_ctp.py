"""소부 공정 단가: 세부 공정 빈 줄은 CTP (12/17)

판 종류 기본값이 CTP라 세부 공정 없는 소부 단가는 CTP 단가로 본다. 같은 조건(외주처·설비·
적용 시작일)의 CTP 줄이 이미 있으면 그대로 둔다.

Revision ID: c5e1a7d3b9f2
Revises: b2f7d9a4c1e3
Create Date: 2026-12-17 23:00:00

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'c5e1a7d3b9f2'
down_revision: Union[str, Sequence[str], None] = 'b2f7d9a4c1e3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE process_rate r
           SET process_detail_id = d.id
          FROM process_detail d
         WHERE d.process_code = 'OP00' AND d.code = 'CTP'
           AND r.process_code = 'OP00' AND r.process_detail_id IS NULL
           AND NOT EXISTS (
               SELECT 1 FROM process_rate c
                WHERE c.process_code = 'OP00' AND c.process_detail_id = d.id
                  AND c.partner_id IS NOT DISTINCT FROM r.partner_id
                  AND c.equipment_id IS NOT DISTINCT FROM r.equipment_id
                  AND c.valid_from IS NOT DISTINCT FROM r.valid_from
           )
        """
    )


def downgrade() -> None:
    pass  # 어느 줄이 비어 있었는지 알 수 없다 (CTP 단가로 그대로 써도 같다)
