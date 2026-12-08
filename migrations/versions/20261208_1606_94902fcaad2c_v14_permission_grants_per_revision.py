"""v14 permission grants per revision

Revision ID: 94902fcaad2c
Revises: 01631017a32f
Create Date: 2026-12-08 16:06:37.710600

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '94902fcaad2c'
down_revision: Union[str, Sequence[str], None] = '01631017a32f'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """개정안 3.13대로: 선발주 = 영업, 남는 수량·목형비 처리 결정 = 영업 팀장·재무."""
    _set("purchase.preorder", ["sales"])
    _set("production.cost.decide", ["sales_lead", "finance"])


def downgrade() -> None:
    _set("purchase.preorder", ["purchasing", "sales_lead", "management"])
    _set("production.cost.decide", ["management", "finance"])


def _set(permission: str, roles: list[str]) -> None:
    op.execute(sa.text("DELETE FROM role_permission WHERE permission = :p").bindparams(p=permission))
    op.execute(
        sa.text(
            "INSERT INTO role_permission (role_code, permission) "
            "SELECT code, :p FROM role WHERE code = ANY(:roles)"
        ).bindparams(p=permission, roles=roles)
    )
