"""입고 수량 차이 처리 (12/22): 납품 일정 상태 requested(확약 요청)·returned(반려),
diff_action(처리 필요·종료·추가 요청·반려)·diff_note·request_of_id, 회신 이력 종류 추가

Revision ID: 5b8e1c2d9f30
Revises: 7d3e2b9c41a6
Create Date: 2026-12-22 17:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '5b8e1c2d9f30'
down_revision: Union[str, Sequence[str], None] = '7d3e2b9c41a6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OLD_STATUS = "status IN ('confirmed','shipped','received','cancelled')"
NEW_STATUS = "status IN ('requested','confirmed','shipped','received','returned','cancelled')"
OLD_KIND = "kind IN ('accept','adjust','reject','change','ship','approve_adjust')"
NEW_KIND = (
    "kind IN ('accept','adjust','reject','change','ship','approve_adjust',"
    "'close','more','return','confirm_more')"
)


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('po_delivery', sa.Column('diff_action', sa.Text(), nullable=True))
    op.add_column('po_delivery', sa.Column('diff_note', sa.Text(), nullable=True))
    op.add_column('po_delivery', sa.Column('request_of_id', sa.BigInteger(), nullable=True))
    op.create_foreign_key(op.f('fk_po_delivery_request_of_id_po_delivery'), 'po_delivery', 'po_delivery', ['request_of_id'], ['id'])
    op.drop_constraint(op.f('ck_po_delivery_status'), 'po_delivery', type_='check')
    op.create_check_constraint('status', 'po_delivery', NEW_STATUS)
    op.create_check_constraint(
        'diff_action', 'po_delivery',
        "diff_action IS NULL OR diff_action IN ('open','closed','more','returned')",
    )
    op.drop_constraint(op.f('ck_po_reply_kind'), 'po_reply', type_='check')
    op.create_check_constraint('kind', 'po_reply', NEW_KIND)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(op.f('ck_po_reply_kind'), 'po_reply', type_='check')
    op.create_check_constraint('kind', 'po_reply', OLD_KIND)
    op.drop_constraint(op.f('ck_po_delivery_diff_action'), 'po_delivery', type_='check')
    op.drop_constraint(op.f('ck_po_delivery_status'), 'po_delivery', type_='check')
    op.create_check_constraint('status', 'po_delivery', OLD_STATUS)
    op.drop_constraint(op.f('fk_po_delivery_request_of_id_po_delivery'), 'po_delivery', type_='foreignkey')
    op.drop_column('po_delivery', 'request_of_id')
    op.drop_column('po_delivery', 'diff_note')
    op.drop_column('po_delivery', 'diff_action')
