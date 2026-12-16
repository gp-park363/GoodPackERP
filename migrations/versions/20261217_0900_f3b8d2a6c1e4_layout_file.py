"""판배열은 목형실 합판 구성 확정으로 (12/17): 합판 구성에 판배열 파일, 생산 판배열(PP02) 정리

생산은 판배열을 정하지 않는다. 기존 PP02 파일은 그 합판 구성의 판배열 파일로 옮기고
(합판 구성마다 가장 최근 것), 끝나지 않은 PP02는 생략으로 닫는다.

Revision ID: f3b8d2a6c1e4
Revises: e2a7c4b9d1f6
Create Date: 2026-12-17 09:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f3b8d2a6c1e4'
down_revision: Union[str, Sequence[str], None] = 'e2a7c4b9d1f6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('layout', sa.Column('file_id', sa.BigInteger(), nullable=True))
    op.create_foreign_key(op.f('fk_layout_file_id_file_object'), 'layout', 'file_object', ['file_id'], ['id'])
    op.execute(
        """
        UPDATE layout l SET file_id = t.file_id
        FROM (
            SELECT DISTINCT ON (j.layout_id) j.layout_id, p.file_id
            FROM prep_task p JOIN job j ON j.id = p.job_id
            WHERE p.task_code = 'PP02' AND p.file_id IS NOT NULL
            ORDER BY j.layout_id, p.id DESC
        ) t
        WHERE l.id = t.layout_id
        """
    )
    op.execute(
        """
        UPDATE prep_task SET status = 'skipped', done_at = now(),
               note = '판배열은 목형실 합판 구성 확정으로 (12/17)'
        WHERE task_code = 'PP02' AND status IN ('open', 'working')
        """
    )


def downgrade() -> None:
    op.drop_constraint(op.f('fk_layout_file_id_file_object'), 'layout', type_='foreignkey')
    op.drop_column('layout', 'file_id')
