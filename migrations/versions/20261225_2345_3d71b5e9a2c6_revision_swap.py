"""리비전으로 바꾸기 (12/25 Q3): 진행 중 수주 라인을 새 리비전으로, 게시판 변경 요청 → 생산리더 승인

Revision ID: 3d71b5e9a2c6
Revises: 2c94dca3c734
Create Date: 2026-12-25 23:45:00

"""
from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3d71b5e9a2c6"
down_revision: str | Sequence[str] | None = "2c94dca3c734"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KINDS = (
    "'qty', 'due', 'cancel_line', 'routing_add', 'routing_update', 'routing_delete', "
    "'routing_adjust', 'wo_outsource', 'supplement', 'cancel_order', "
    "'component_add', 'component_update', 'component_delete'"
)
OLD = f"kind IN ({_KINDS})"
NEW = f"kind IN ({_KINDS}, 'revision_swap')"


def upgrade() -> None:
    op.drop_constraint(op.f("ck_change_request_kind"), "change_request", type_="check")
    op.create_check_constraint("kind", "change_request", NEW)


def downgrade() -> None:
    op.execute(
        "UPDATE board_post SET change_request_id = NULL WHERE change_request_id IN "
        "(SELECT id FROM change_request WHERE kind = 'revision_swap')"
    )
    op.execute("DELETE FROM change_request WHERE kind = 'revision_swap'")
    op.drop_constraint(op.f("ck_change_request_kind"), "change_request", type_="check")
    op.create_check_constraint("kind", "change_request", OLD)
