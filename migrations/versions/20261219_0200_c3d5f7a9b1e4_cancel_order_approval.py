"""수주 전체 취소 승인 (12/18): 생산 확정한 수주 전체 취소 = 영업 요청 → 생산리더 승인, 영업리더 알림

Revision ID: c3d5f7a9b1e4
Revises: b2c4e6f8a1d3
Create Date: 2026-12-19 02:00:00

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'c3d5f7a9b1e4'
down_revision: Union[str, Sequence[str], None] = 'b2c4e6f8a1d3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_KINDS = "'qty', 'due', 'cancel_line', 'routing_add', 'routing_update', 'routing_delete', " \
    "'routing_adjust', 'wo_outsource', 'supplement'"
OLD = f"kind IN ({_KINDS})"
NEW = f"kind IN ({_KINDS}, 'cancel_order')"


def upgrade() -> None:
    op.drop_constraint(op.f("ck_change_request_kind"), "change_request", type_="check")
    op.create_check_constraint("kind", "change_request", NEW)


def downgrade() -> None:
    op.execute("DELETE FROM change_request WHERE kind = 'cancel_order'")
    op.drop_constraint(op.f("ck_change_request_kind"), "change_request", type_="check")
    op.create_check_constraint("kind", "change_request", OLD)
