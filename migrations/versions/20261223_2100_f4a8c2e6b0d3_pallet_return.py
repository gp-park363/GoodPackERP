"""파렛트 회수 (12/23): 회수 대상 파렛트 종류(임대 KCC·KPP 등), 회수 입고를 출하 건에 연결.

Revision ID: f4a8c2e6b0d3
Revises: e2b6c8d4f0a1
Create Date: 2026-12-23 21:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f4a8c2e6b0d3'
down_revision: Union[str, Sequence[str], None] = 'e2b6c8d4f0a1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'pallet_type',
        sa.Column('returnable', sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.alter_column('pallet_type', 'returnable', server_default=None)
    # 임대 파렛트(KCC·KPP)는 회수 대상으로 시작한다
    op.execute("UPDATE pallet_type SET returnable = true WHERE upper(kind) IN ('KCC', 'KPP')")
    op.add_column('pallet_move', sa.Column('shipment_id', sa.BigInteger(), nullable=True))
    op.create_foreign_key(
        op.f('fk_pallet_move_shipment_id_shipment'), 'pallet_move', 'shipment',
        ['shipment_id'], ['id'],
    )
    op.create_index(op.f('ix_pallet_move_shipment_id'), 'pallet_move', ['shipment_id'])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f('ix_pallet_move_shipment_id'), table_name='pallet_move')
    op.drop_constraint(op.f('fk_pallet_move_shipment_id_shipment'), 'pallet_move', type_='foreignkey')
    op.drop_column('pallet_move', 'shipment_id')
    op.drop_column('pallet_type', 'returnable')
