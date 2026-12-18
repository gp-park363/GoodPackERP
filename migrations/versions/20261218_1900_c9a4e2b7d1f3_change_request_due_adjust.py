"""변경 요청 종류 추가 (12/18): 납기 변경(영업 → 생산관리 승인), 공정 조정(생산관리 → 영업 승인)

Revision ID: c9a4e2b7d1f3
Revises: b7e3d1a9c5f2
Create Date: 2026-12-18 19:00:00

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'c9a4e2b7d1f3'
down_revision: Union[str, Sequence[str], None] = 'b7e3d1a9c5f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NEW = (
    "kind IN ('qty', 'due', 'cancel_line', 'routing_add', 'routing_update', "
    "'routing_delete', 'routing_adjust')"
)
OLD = "kind IN ('qty', 'cancel_line', 'routing_add', 'routing_update', 'routing_delete')"


def upgrade() -> None:
    op.drop_constraint(op.f("ck_change_request_kind"), "change_request", type_="check")
    op.create_check_constraint("kind", "change_request", NEW)


def downgrade() -> None:
    op.execute("DELETE FROM change_request WHERE kind IN ('due', 'routing_adjust')")
    op.drop_constraint(op.f("ck_change_request_kind"), "change_request", type_="check")
    op.create_check_constraint("kind", "change_request", OLD)
