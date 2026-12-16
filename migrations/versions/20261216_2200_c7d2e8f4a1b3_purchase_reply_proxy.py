"""공급사 회신 대리 입력 권한을 발주서 작성과 나눔 (12/16): 생산관리도 대리 입력

Revision ID: c7d2e8f4a1b3
Revises: a1c5e9d3b7f2
Create Date: 2026-12-16 22:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c7d2e8f4a1b3'
down_revision: Union[str, Sequence[str], None] = 'a1c5e9d3b7f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 생산관리: 전화·메일로 받은 회신·일정 변경을 바로 넣는다. 구매는 발주서 작성 권한으로도 된다
ROLES = ("planning", "purchasing")
PERM = "purchase.reply.proxy"


def upgrade() -> None:
    for r in ROLES:
        op.execute(
            sa.text(
                "INSERT INTO role_permission (role_code, permission) "
                "SELECT :r, :p WHERE :r IN (SELECT code FROM role) ON CONFLICT DO NOTHING"
            ).bindparams(r=r, p=PERM)
        )


def downgrade() -> None:
    op.execute(sa.text("DELETE FROM role_permission WHERE permission = :p").bindparams(p=PERM))
