"""소부는 디자인부 출력실 (12/16): 출력실에 소부 처리 권한

Revision ID: e7b3d9f2a6c1
Revises: d5a2c8e4f1b6
Create Date: 2026-12-16 18:00:00

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'e7b3d9f2a6c1'
down_revision: Union[str, Sequence[str], None] = 'd5a2c8e4f1b6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """소부 작업 목록은 디자인 › 출력. 현장(floor)은 재소부 요청에 같은 권한을 써서 그대로 둔다."""
    op.execute(
        "INSERT INTO role_permission (role_code, permission) "
        "SELECT 'design_output', 'production.plate.edit' "
        "WHERE 'design_output' IN (SELECT code FROM role) ON CONFLICT DO NOTHING"
    )
    op.execute(
        "UPDATE role SET description = '교정지 번호·별색·CIP 데이터, 소부 작업' "
        "WHERE code = 'design_output' AND (description IS NULL OR description = '')"
    )


def downgrade() -> None:
    op.execute(
        "DELETE FROM role_permission "
        "WHERE role_code = 'design_output' AND permission = 'production.plate.edit'"
    )
