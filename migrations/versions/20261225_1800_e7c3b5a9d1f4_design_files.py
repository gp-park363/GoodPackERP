"""디자인 파일 (12/25 디자인 메뉴 정리): 고객 파일(의뢰)·디자인 파일·후가공 금형 파일·기타(디자인 작업)

- design_file: 종류, 의뢰 또는 디자인 작업, 파일, 비고, 바뀐 때(지난 파일).
- design.design_file_id(디자인 대장에서 올린 원본 하나)를 design_file(디자인 파일)로 옮기고 없앤다.
- prep_task.design_file_id: 박·수지판 발주에 연결한 후가공 금형 파일.
- 박·수지판 대장은 영업이 관리하고 디자인은 조회만: 디자인 역할에서 masterdata.asset.plate를 뺀다.

Revision ID: e7c3b5a9d1f4
Revises: d4f1a8c2e7b3
Create Date: 2026-12-25 18:00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e7c3b5a9d1f4"
down_revision: Union[str, Sequence[str], None] = "d4f1a8c2e7b3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "design_file",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("request_id", sa.BigInteger(), sa.ForeignKey("design_request.id", name="fk_design_file_request_id_design_request")),
        sa.Column("design_id", sa.BigInteger(), sa.ForeignKey("design.id", name="fk_design_file_design_id_design")),
        sa.Column("file_id", sa.BigInteger(), sa.ForeignKey("file_object.id", name="fk_design_file_file_id_file_object"), nullable=False),
        sa.Column("note", sa.Text()),
        sa.Column("replaced_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("created_by", sa.BigInteger(), sa.ForeignKey("app_user.id", name="fk_design_file_created_by_app_user")),
        sa.Column("updated_by", sa.BigInteger(), sa.ForeignKey("app_user.id", name="fk_design_file_updated_by_app_user")),
        sa.CheckConstraint("kind IN ('customer','design','tooling','etc')", name="kind"),
        sa.CheckConstraint(
            "(kind = 'customer' AND request_id IS NOT NULL)"
            " OR (kind <> 'customer' AND design_id IS NOT NULL)",
            name="owner",
        ),
    )  # fmt: skip
    op.create_index("ix_design_file_request_id", "design_file", ["request_id"])
    op.create_index("ix_design_file_design_id", "design_file", ["design_id"])
    op.execute(
        "INSERT INTO design_file (kind, design_id, file_id, created_at, updated_at,"
        " created_by, updated_by)"
        " SELECT 'design', id, design_file_id, updated_at, updated_at, updated_by, updated_by"
        " FROM design WHERE design_file_id IS NOT NULL"
    )
    op.drop_column("design", "design_file_id")
    op.add_column(
        "prep_task",
        sa.Column(
            "design_file_id",
            sa.BigInteger(),
            sa.ForeignKey("design_file.id", name="fk_prep_task_design_file_id_design_file"),
        ),
    )
    op.execute(
        "DELETE FROM role_permission"
        " WHERE role_code = 'design' AND permission = 'masterdata.asset.plate'"
    )


def downgrade() -> None:
    op.execute(
        "INSERT INTO role_permission (role_code, permission)"
        " SELECT 'design', 'masterdata.asset.plate'"
        " WHERE EXISTS (SELECT 1 FROM role WHERE code = 'design')"
        " ON CONFLICT DO NOTHING"
    )
    op.drop_column("prep_task", "design_file_id")
    op.add_column(
        "design",
        sa.Column(
            "design_file_id",
            sa.BigInteger(),
            sa.ForeignKey("file_object.id", name="fk_design_design_file_id_file_object"),
        ),
    )
    op.execute(
        "UPDATE design d SET design_file_id = f.file_id FROM design_file f"
        " WHERE f.design_id = d.id AND f.kind = 'design' AND f.replaced_at IS NULL"
    )
    op.drop_table("design_file")
