"""첫 로그인 때 비밀번호 변경 (12/21)

- app_user.must_change_password: 관리자가 비밀번호를 정해 준 계정. 본인이 바꾸기 전에는 다른 화면을 못 쓴다
- 이미 있는 계정은 한 번도 로그인하지 않은 것만 켠다 (쓰고 있는 사람은 그대로)

Revision ID: d7f1b3a5c9e2
Revises: c3e5a7b9d1f4
Create Date: 2026-12-21 14:00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d7f1b3a5c9e2"
down_revision: Union[str, Sequence[str], None] = "c3e5a7b9d1f4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "app_user",
        sa.Column(
            "must_change_password", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
    )
    op.execute("UPDATE app_user SET must_change_password = true WHERE last_login_at IS NULL")


def downgrade() -> None:
    op.drop_column("app_user", "must_change_password")
