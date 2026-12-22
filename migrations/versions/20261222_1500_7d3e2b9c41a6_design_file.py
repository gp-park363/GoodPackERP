"""디자인 파일 (12/22): design.design_file_id — 디자인 대장에서 올리는 원본 데이터 (컨펌본과 따로)

Revision ID: 7d3e2b9c41a6
Revises: 184fa510d320
Create Date: 2026-12-22 15:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '7d3e2b9c41a6'
down_revision: Union[str, Sequence[str], None] = '184fa510d320'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('design', sa.Column('design_file_id', sa.BigInteger(), nullable=True))
    op.create_foreign_key(op.f('fk_design_design_file_id_file_object'), 'design', 'file_object', ['design_file_id'], ['id'])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(op.f('fk_design_design_file_id_file_object'), 'design', type_='foreignkey')
    op.drop_column('design', 'design_file_id')
