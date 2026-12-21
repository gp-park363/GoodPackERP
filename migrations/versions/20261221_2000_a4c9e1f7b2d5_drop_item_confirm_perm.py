"""품목 [확인] 단계 없앰: 확인 권한 삭제 (12/21)

등록·수정 권한자가 저장하면 바로 '사용'이다. 품목 자료는 바꾸지 않는다.

Revision ID: a4c9e1f7b2d5
Revises: f1b4d7a9c3e6
Create Date: 2026-12-21 20:00:00

"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a4c9e1f7b2d5"
down_revision: Union[str, Sequence[str], None] = "f1b4d7a9c3e6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("DELETE FROM role_permission WHERE permission = 'masterdata.item.confirm'")


def downgrade() -> None:
    """원래 갖고 있던 생산관리 역할에만 되돌린다."""
    op.execute(
        "INSERT INTO role_permission (role_code, permission) "
        "SELECT code, 'masterdata.item.confirm' FROM role WHERE code = 'planning' "
        "ON CONFLICT DO NOTHING"
    )
