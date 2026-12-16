"""재소부 요청 권한을 소부 처리와 나눔 (12/16)

Revision ID: f8c4e1a7b2d9
Revises: e7b3d9f2a6c1
Create Date: 2026-12-16 19:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f8c4e1a7b2d9'
down_revision: Union[str, Sequence[str], None] = 'e7b3d9f2a6c1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 소부 처리는 출력실만. 현장·생산관리는 재소부 요청만
MOVED = ("floor", "planning")


def _exec(sql: str, **kw) -> None:
    op.execute(sa.text(sql).bindparams(**kw))


def upgrade() -> None:
    for r in MOVED:
        _exec(
            "INSERT INTO role_permission (role_code, permission) "
            "SELECT :r, 'production.plate.remake' WHERE :r IN (SELECT code FROM role) "
            "ON CONFLICT DO NOTHING",
            r=r,
        )
        _exec(
            "DELETE FROM role_permission WHERE role_code = :r AND permission = 'production.plate.edit'",
            r=r,
        )
    op.execute("UPDATE role SET name = '생산현장' WHERE code = 'floor' AND name = '소부·현장'")


def downgrade() -> None:
    op.execute("UPDATE role SET name = '소부·현장' WHERE code = 'floor' AND name = '생산현장'")
    for r in MOVED:
        _exec(
            "INSERT INTO role_permission (role_code, permission) "
            "SELECT :r, 'production.plate.edit' WHERE :r IN (SELECT code FROM role) "
            "ON CONFLICT DO NOTHING",
            r=r,
        )
    op.execute("DELETE FROM role_permission WHERE permission = 'production.plate.remake'")
