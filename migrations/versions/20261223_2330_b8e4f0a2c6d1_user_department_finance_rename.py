"""사용자 부서 (12/23) + 재무 역할 이름을 경리로.

- app_user.department: 영업부·디자인부·생산부·관리부·경리부 (내부 계정, 표시·찾기용)
- 역할 이름: 재무 → 경리, 재무리더 → 경리리더, 재무조회 → 경리조회 (코드는 그대로)

Revision ID: b8e4f0a2c6d1
Revises: a7d3e9b1c5f2
Create Date: 2026-12-23 23:30:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b8e4f0a2c6d1'
down_revision: Union[str, Sequence[str], None] = 'a7d3e9b1c5f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

RENAMES = (("finance", "재무", "경리"), ("finance_lead", "재무리더", "경리리더"),
           ("view_finance", "재무조회", "경리조회"))


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('app_user', sa.Column('department', sa.Text(), nullable=True))
    for code, old, new in RENAMES:
        op.execute(sa.text("UPDATE role SET name = :new WHERE code = :code AND name = :old")
                   .bindparams(code=code, old=old, new=new))


def downgrade() -> None:
    """Downgrade schema."""
    for code, old, new in RENAMES:
        op.execute(sa.text("UPDATE role SET name = :old WHERE code = :code AND name = :new")
                   .bindparams(code=code, old=old, new=new))
    op.drop_column('app_user', 'department')
