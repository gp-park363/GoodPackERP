"""포장은 공정이 아니다 (12/23 수정): 마지막 공정(탈지·접착·조립) 실적에서 포장 정보를 넣는다.

- 품목 라우팅·표준 공정 순서에서 포장(OP08)을 뺀다. 포장 공정은 사용 안 함.
- 파렛트 출고 용도 (고객 납품용·외주 공정용·반납·기타), 포장 파렛트의 개체 Lot

Revision ID: d7e1a3c5b9f4
Revises: c3a9e5f1d7b2
Create Date: 2026-12-23 15:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd7e1a3c5b9f4'
down_revision: Union[str, Sequence[str], None] = 'c3a9e5f1d7b2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('pallet_move', sa.Column('purpose', sa.Text(), nullable=True))
    op.create_check_constraint(
        'purpose', 'pallet_move',
        "purpose IS NULL OR purpose IN ('customer','outsource','return','etc')",
    )
    op.add_column('pack_pallet', sa.Column('piece_lot_id', sa.BigInteger(), nullable=True))
    op.create_foreign_key(op.f('fk_pack_pallet_piece_lot_id_piece_lot'), 'pack_pallet', 'piece_lot', ['piece_lot_id'], ['id'])
    op.create_index(op.f('ix_pack_pallet_piece_lot_id'), 'pack_pallet', ['piece_lot_id'])
    op.execute(
        "UPDATE pack_pallet pp SET piece_lot_id = wo.piece_lot_id "
        "FROM work_order wo WHERE wo.id = pp.work_order_id"
    )
    # 포장을 공정에서 뺀다 (이미 만든 Job의 포장 작업지시는 그대로: 그 화면에서 포장 정보를 넣는다)
    op.execute("DELETE FROM routing_line WHERE process_code = 'OP08'")
    op.execute(
        "UPDATE routing_template SET steps = "
        "trim(both '>' from replace(replace('>' || steps || '>', '>OP08>', '>'), '>>', '>'))"
        " WHERE steps LIKE '%OP08%'"
    )
    op.execute(
        "UPDATE routing_template SET outsourced_steps = NULLIF(trim(both ',' from "
        "replace(replace(outsourced_steps, 'OP08', ''), ',,', ',')), '') "
        "WHERE outsourced_steps LIKE '%OP08%'"
    )
    op.execute(
        "UPDATE process SET is_active = false, "
        "note = '12/23: 포장은 공정이 아니에요. 마지막 공정(탈지·접착·조립) 실적에서 포장 정보를 넣어요' "
        "WHERE code = 'OP08'"
    )


def downgrade() -> None:
    """Downgrade schema. (지운 포장 라우팅 줄은 되살리지 않는다)"""
    op.execute("UPDATE process SET is_active = true WHERE code = 'OP08'")
    op.drop_index(op.f('ix_pack_pallet_piece_lot_id'), table_name='pack_pallet')
    op.drop_constraint(op.f('fk_pack_pallet_piece_lot_id_piece_lot'), 'pack_pallet', type_='foreignkey')
    op.drop_column('pack_pallet', 'piece_lot_id')
    op.drop_constraint(op.f('ck_pallet_move_purpose'), 'pallet_move', type_='check')
    op.drop_column('pallet_move', 'purpose')
