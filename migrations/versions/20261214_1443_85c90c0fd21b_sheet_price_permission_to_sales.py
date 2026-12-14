"""sheet price permission to sales

Revision ID: 85c90c0fd21b
Revises: c80d192c2624
Create Date: 2026-12-14 14:43:12.034688

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '85c90c0fd21b'
down_revision: Union[str, Sequence[str], None] = 'c80d192c2624'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """원지·원단 표준 단가 등록·수정은 영업 (12/14)."""
    op.execute(
        "INSERT INTO role_permission (role_code, permission) "
        "SELECT r, 'masterdata.sheet_price.edit' FROM unnest(ARRAY['sales']) AS r "
        "WHERE r IN (SELECT code FROM role) ON CONFLICT DO NOTHING"
    )


def downgrade() -> None:
    op.execute("DELETE FROM role_permission WHERE permission = 'masterdata.sheet_price.edit'")
