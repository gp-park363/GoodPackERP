"""설비 관리는 관리부 역할 (12/17): 구매/외주에 준 설비 수정·이력 권한을 거둔다

설비 정보 수정 = 관리부. 점검·수리·고장 이력 기록 = 관리부·생산관리·현장 (그대로).
메뉴는 자재구매 › 설비 (설비 대장 · 수리 내역).

Revision ID: f7c4a2e9b5d1
Revises: e5b3f1a7c9d2
Create Date: 2026-12-17 17:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f7c4a2e9b5d1'
down_revision: Union[str, Sequence[str], None] = 'e5b3f1a7c9d2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

REMOVE = [("purchasing", "masterdata.equipment.edit"), ("purchasing", "masterdata.equipment.log")]


def upgrade() -> None:
    for r, p in REMOVE:
        op.execute(
            sa.text(
                "DELETE FROM role_permission WHERE role_code = :r AND permission = :p"
            ).bindparams(r=r, p=p)
        )


def downgrade() -> None:
    for r, p in REMOVE:
        op.execute(
            sa.text(
                "INSERT INTO role_permission (role_code, permission) "
                "SELECT :r, :p WHERE :r IN (SELECT code FROM role) ON CONFLICT DO NOTHING"
            ).bindparams(r=r, p=p)
        )
