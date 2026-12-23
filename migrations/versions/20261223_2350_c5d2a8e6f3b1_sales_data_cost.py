"""영업에 원가 보기(data.cost) (12/23): 수주 상세 › 취소 손실 금액

data.cost는 지금까지 화면에서 쓰지 않았다(경리·경리 조회만 가짐). 취소 손실 금액을 영업도 본다.

Revision ID: c5d2a8e6f3b1
Revises: b8e4f0a2c6d1
Create Date: 2026-12-23 23:50:00

"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c5d2a8e6f3b1"
down_revision: Union[str, Sequence[str], None] = "b8e4f0a2c6d1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "INSERT INTO role_permission (role_code, permission) "
        "SELECT code, 'data.cost' FROM role WHERE code = 'sales' "
        "ON CONFLICT DO NOTHING"
    )


def downgrade() -> None:
    op.execute("DELETE FROM role_permission WHERE role_code = 'sales' AND permission = 'data.cost'")
