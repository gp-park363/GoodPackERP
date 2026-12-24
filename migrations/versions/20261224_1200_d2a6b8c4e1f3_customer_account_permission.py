"""고객 계좌 보기(data.account) (12/24): 영업·경리·관리와 각 리더만

기준정보 회의 12/21 계좌 칸(은행·계좌번호·예금주·비고)은 12/24 사용자가 확정했다.
조회 역할(영업조회·경리조회·관리조회)에는 주지 않는다. 필요하면 역할·권한 화면에서 더한다.

함께: 12/20에 지운 기존 화면(classic) 전환 설정 ui.shell이 운영 DB에 남아 있으면 지운다.

Revision ID: d2a6b8c4e1f3
Revises: a1f7c3d9e2b4
Create Date: 2026-12-24 12:00:00

"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d2a6b8c4e1f3"
down_revision: Union[str, Sequence[str], None] = "a1f7c3d9e2b4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ROLES = "('sales', 'sales_lead', 'finance', 'finance_lead', 'management', 'management_lead')"


def upgrade() -> None:
    op.execute(
        "INSERT INTO role_permission (role_code, permission) "
        f"SELECT code, 'data.account' FROM role WHERE code IN {ROLES} "
        "ON CONFLICT DO NOTHING"
    )
    op.execute("DELETE FROM setting WHERE key = 'ui.shell'")


def downgrade() -> None:
    op.execute("DELETE FROM role_permission WHERE permission = 'data.account'")
