"""부족분 추가 생산 승인 (12/18): 생산관리 요청 → 생산리더 승인, 변경 요청 종류 supplement

Revision ID: b2c4e6f8a1d3
Revises: ad0b4332b4c9
Create Date: 2026-12-19 01:00:00

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'b2c4e6f8a1d3'
down_revision: Union[str, Sequence[str], None] = 'ad0b4332b4c9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_KINDS = "'qty', 'due', 'cancel_line', 'routing_add', 'routing_update', 'routing_delete', " \
    "'routing_adjust', 'wo_outsource'"
OLD = f"kind IN ({_KINDS})"
NEW = f"kind IN ({_KINDS}, 'supplement')"


def upgrade() -> None:
    op.drop_constraint(op.f("ck_change_request_kind"), "change_request", type_="check")
    op.create_check_constraint("kind", "change_request", NEW)


def downgrade() -> None:
    op.execute("DELETE FROM change_request WHERE kind = 'supplement'")
    op.drop_constraint(op.f("ck_change_request_kind"), "change_request", type_="check")
    op.create_check_constraint("kind", "change_request", OLD)
