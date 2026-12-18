"""생산리더도 생산 확정 수동 실행 (12/18): 전체 수주. 실행은 생산 확정 조건 검사를 거친다.

Revision ID: f7d2b8c4e1a6
Revises: e5c1a7b3d9f2
Create Date: 2026-12-18 22:00:00

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'f7d2b8c4e1a6'
down_revision: Union[str, Sequence[str], None] = 'e5c1a7b3d9f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "INSERT INTO role_permission (role_code, permission) "
        "VALUES ('production_lead', 'sales.order.release') ON CONFLICT DO NOTHING"
    )
    op.execute(
        "UPDATE role SET description = "
        "'리더: 생산 확정 뒤 변경 승인 (수량·납기·라인 취소·공정), 생산 확정 수동 실행' "
        "WHERE code = 'production_lead'"
    )


def downgrade() -> None:
    op.execute(
        "DELETE FROM role_permission "
        "WHERE role_code = 'production_lead' AND permission = 'sales.order.release'"
    )
    op.execute(
        "UPDATE role SET description = "
        "'리더: 생산 확정 뒤 변경 승인 (수량·납기·라인 취소·공정)' WHERE code = 'production_lead'"
    )
