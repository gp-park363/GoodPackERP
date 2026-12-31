"""영업리더의 견적 권한, 견적 안에 가져온 칼선 (box_cals 견적 이식 7-4, 가이드 5.6)

견적은 작성자와 영업리더만 고친다. 견적 안의 조·칼사이즈를 목형실이 확정한 칼선에서 가져온다.

Revision ID: a9c1e3f5b7d2
Revises: f8b0d2e4a6c9
Create Date: 2027-01-01 00:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a9c1e3f5b7d2"
down_revision: str | Sequence[str] | None = "f8b0d2e4a6c9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PERM = "sales.quote.lead"
FK = "fk_quote_option_dieline_id_dieline"


def upgrade() -> None:
    op.add_column("quote_option", sa.Column("dieline_id", sa.BigInteger(), nullable=True))
    op.create_foreign_key(op.f(FK), "quote_option", "dieline", ["dieline_id"], ["id"])
    op.execute(
        "INSERT INTO role_permission (role_code, permission) "
        f"SELECT 'sales_lead', '{PERM}' WHERE 'sales_lead' IN (SELECT code FROM role) "
        "ON CONFLICT DO NOTHING"
    )


def downgrade() -> None:
    op.execute(f"DELETE FROM role_permission WHERE permission = '{PERM}'")
    op.drop_constraint(op.f(FK), "quote_option", type_="foreignkey")
    op.drop_column("quote_option", "dieline_id")
