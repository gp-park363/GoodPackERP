"""박·수지판 대장 (12/17): 박·형압판(MT)·수지판(MP) 자산은 영업이 관리

목형 대장(MD) = 목형실 (masterdata.asset.edit 그대로). 박·수지판 대장 = 박·수지판을
발주·입고하는 역할 (영업, 추가 역할 design_plate): 새 권한 masterdata.asset.plate.
박·수지판 발주 권한(production.plate.foil)이 있는 역할에 준다.

Revision ID: b8d3e6a1c4f7
Revises: f7c4a2e9b5d1
Create Date: 2026-12-17 18:00:00

"""
from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'b8d3e6a1c4f7'
down_revision: str | Sequence[str] | None = 'f7c4a2e9b5d1'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "INSERT INTO role_permission (role_code, permission) "
        "SELECT role_code, 'masterdata.asset.plate' FROM role_permission "
        "WHERE permission = 'production.plate.foil' "
        "ON CONFLICT DO NOTHING"
    )


def downgrade() -> None:
    op.execute("DELETE FROM role_permission WHERE permission = 'masterdata.asset.plate'")
