"""목형 파일 (12/25 목형 메뉴 정리): design_file에 판(layout_id) 칸과 목형 종류를 더한다.

- 종류: die_customer 고객 도면 · layout 판배열 파일 · cutline 칼선 도면 · die_etc 기타 (모두 판에 붙음)
- 지금 판배열 파일(layout.file_id)을 판배열 종류로 옮긴다. layout.file_id는 「지금 판배열 파일」로
  그대로 둔다 (생산·외주처 포털이 받는 파일).

Revision ID: f2a6c9e4b7d8
Revises: e7c3b5a9d1f4
Create Date: 2026-12-25 21:00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f2a6c9e4b7d8"
down_revision: Union[str, Sequence[str], None] = "e7c3b5a9d1f4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DIE_KINDS = "('die_customer','layout','cutline','die_etc')"


def upgrade() -> None:
    op.add_column(
        "design_file",
        sa.Column(
            "layout_id",
            sa.BigInteger(),
            sa.ForeignKey("layout.id", name="fk_design_file_layout_id_layout"),
        ),
    )
    op.create_index("ix_design_file_layout_id", "design_file", ["layout_id"])
    op.execute("ALTER TABLE design_file DROP CONSTRAINT ck_design_file_kind")
    op.execute("ALTER TABLE design_file DROP CONSTRAINT ck_design_file_owner")
    op.create_check_constraint(
        "kind",
        "design_file",
        "kind IN ('customer','design','tooling','etc','die_customer','layout','cutline','die_etc')",
    )
    op.create_check_constraint(
        "owner",
        "design_file",
        "(kind = 'customer' AND request_id IS NOT NULL)"
        f" OR (kind IN {DIE_KINDS} AND layout_id IS NOT NULL)"
        " OR (kind IN ('design','tooling','etc') AND design_id IS NOT NULL)",
    )
    op.execute(
        "INSERT INTO design_file (kind, layout_id, file_id, created_at, updated_at,"
        " created_by, updated_by)"
        " SELECT 'layout', id, file_id, updated_at, updated_at, updated_by, updated_by"
        " FROM layout WHERE file_id IS NOT NULL"
    )


def downgrade() -> None:
    op.execute(
        "UPDATE prep_task SET design_file_id = NULL WHERE design_file_id IN"
        f" (SELECT id FROM design_file WHERE kind IN {DIE_KINDS})"
    )
    op.execute(f"DELETE FROM design_file WHERE kind IN {DIE_KINDS}")
    op.execute("ALTER TABLE design_file DROP CONSTRAINT ck_design_file_kind")
    op.execute("ALTER TABLE design_file DROP CONSTRAINT ck_design_file_owner")
    op.create_check_constraint(
        "kind", "design_file", "kind IN ('customer','design','tooling','etc')"
    )
    op.create_check_constraint(
        "owner",
        "design_file",
        "(kind = 'customer' AND request_id IS NOT NULL)"
        " OR (kind <> 'customer' AND design_id IS NOT NULL)",
    )
    op.drop_index("ix_design_file_layout_id", "design_file")
    op.drop_column("design_file", "layout_id")
