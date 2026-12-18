"""작업지시 외주 변경 (12/18): 생산 확정된 Job의 외주 공정을 자체로 돌리거나 업체를 바꾼다 (영업 승인)

- 변경 요청 종류 wo_outsource
- 외주 발주: 작업지시마다 하나 → 취소 아닌 발주가 하나 (업체를 바꾸면 앞 발주는 취소, 새로 낸다)

Revision ID: 9655528f609c
Revises: f7d2b8c4e1a6
Create Date: 2026-12-18 23:00:00

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '9655528f609c'
down_revision: Union[str, Sequence[str], None] = 'f7d2b8c4e1a6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_KINDS = "'qty', 'due', 'cancel_line', 'routing_add', 'routing_update', 'routing_delete', " \
    "'routing_adjust'"
OLD = f"kind IN ({_KINDS})"
NEW = f"kind IN ({_KINDS}, 'wo_outsource')"


def upgrade() -> None:
    op.drop_constraint(op.f("ck_change_request_kind"), "change_request", type_="check")
    op.create_check_constraint("kind", "change_request", NEW)
    op.drop_constraint(op.f('uq_outsource_order_work_order_id'), 'outsource_order', type_='unique')
    op.create_index(
        op.f('ix_outsource_order_work_order_id'), 'outsource_order', ['work_order_id'],
        unique=False,
    )
    op.create_index(
        'uq_outsource_order_active_wo', 'outsource_order', ['work_order_id'], unique=True,
        postgresql_where=sa.text("status <> 'cancelled'"),
    )


def downgrade() -> None:
    op.drop_index('uq_outsource_order_active_wo', table_name='outsource_order')
    op.drop_index(op.f('ix_outsource_order_work_order_id'), table_name='outsource_order')
    op.create_unique_constraint(
        op.f('uq_outsource_order_work_order_id'), 'outsource_order', ['work_order_id']
    )
    op.execute("DELETE FROM change_request WHERE kind = 'wo_outsource'")
    op.drop_constraint(op.f("ck_change_request_kind"), "change_request", type_="check")
    op.create_check_constraint("kind", "change_request", OLD)
