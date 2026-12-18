"""구성품 추가·변경·삭제 승인 (12/18): 생산 중 품목은 영업 요청 → 생산리더 승인, 영업리더 알림

Revision ID: d4e6a8c0b2f5
Revises: c3d5f7a9b1e4
Create Date: 2026-12-19 03:00:00

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'd4e6a8c0b2f5'
down_revision: Union[str, Sequence[str], None] = 'c3d5f7a9b1e4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_KINDS = "'qty', 'due', 'cancel_line', 'routing_add', 'routing_update', 'routing_delete', " \
    "'routing_adjust', 'wo_outsource', 'supplement', 'cancel_order'"
OLD = f"kind IN ({_KINDS})"
NEW = f"kind IN ({_KINDS}, 'component_add', 'component_update', 'component_delete')"


def upgrade() -> None:
    op.drop_constraint(op.f("ck_change_request_kind"), "change_request", type_="check")
    op.create_check_constraint("kind", "change_request", NEW)


def downgrade() -> None:
    op.execute("DELETE FROM change_request WHERE kind LIKE 'component_%'")
    op.drop_constraint(op.f("ck_change_request_kind"), "change_request", type_="check")
    op.create_check_constraint("kind", "change_request", OLD)
