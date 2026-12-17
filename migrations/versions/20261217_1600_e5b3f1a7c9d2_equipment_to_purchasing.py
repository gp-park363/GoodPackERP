"""설비 대장은 자재구매 업무 (12/17): 설비 정보 수정 권한을 생산관리 → 구매/외주로

점검·수리·고장 이력 기록은 그대로 (현장·생산관리·관리부). 관리부 수정 권한도 그대로.

Revision ID: e5b3f1a7c9d2
Revises: c2e7a9d4f8b1
Create Date: 2026-12-17 16:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e5b3f1a7c9d2'
down_revision: Union[str, Sequence[str], None] = 'c2e7a9d4f8b1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ADD = [("purchasing", "masterdata.equipment.edit"), ("purchasing", "masterdata.equipment.log")]
REMOVE = [("planning", "masterdata.equipment.edit")]


def _add(pairs) -> None:
    for r, p in pairs:
        op.execute(
            sa.text(
                "INSERT INTO role_permission (role_code, permission) "
                "SELECT :r, :p WHERE :r IN (SELECT code FROM role) ON CONFLICT DO NOTHING"
            ).bindparams(r=r, p=p)
        )


def _remove(pairs) -> None:
    for r, p in pairs:
        op.execute(
            sa.text(
                "DELETE FROM role_permission WHERE role_code = :r AND permission = :p"
            ).bindparams(r=r, p=p)
        )


def upgrade() -> None:
    _add(ADD)
    _remove(REMOVE)


def downgrade() -> None:
    _add(REMOVE)
    _remove(ADD)
