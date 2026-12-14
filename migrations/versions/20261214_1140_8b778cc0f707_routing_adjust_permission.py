"""제품 공정 정보 (변경 검토 3.4): 라우팅 전체 수정은 영업, 생산은 조정만 (사내/외주·외주처·세부 공정·순서)

Revision ID: 8b778cc0f707
Revises: 66e9184c4970
Create Date: 2026-12-14 11:40:19.663190

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '8b778cc0f707'
down_revision: Union[str, Sequence[str], None] = '66e9184c4970'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

GRANTS = {
    "masterdata.routing.edit": ["sales", "sales_lead"],  # 처음 작성·공정 추가·삭제 = 영업
    "masterdata.routing.adjust": ["planning"],  # 생산관리
}


def upgrade() -> None:
    """Upgrade schema."""
    op.execute(
        "DELETE FROM role_permission "
        "WHERE permission = 'masterdata.routing.edit' AND role_code = 'planning'"
    )
    for perm, roles in GRANTS.items():
        op.execute(
            "INSERT INTO role_permission (role_code, permission) "
            f"SELECT r, '{perm}' FROM unnest(ARRAY[{', '.join(repr(r) for r in roles)}]) AS r "
            "WHERE r IN (SELECT code FROM role) ON CONFLICT DO NOTHING"
        )


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("DELETE FROM role_permission WHERE permission = 'masterdata.routing.adjust'")
    op.execute(
        "DELETE FROM role_permission WHERE permission = 'masterdata.routing.edit' "
        "AND role_code IN ('sales', 'sales_lead')"
    )
    op.execute(
        "INSERT INTO role_permission (role_code, permission) "
        "VALUES ('planning', 'masterdata.routing.edit') ON CONFLICT DO NOTHING"
    )
