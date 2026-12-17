"""판배열 ↔ 목형·판 n:1 (12/17)

판배열(합판 구성) 하나에 목형 1, 수지판 1, 박·형압판은 후가공 세부 공정마다 1을 연결하고,
같은 목형·판을 여러 판배열이 함께 쓴다. 지금 목형·판의 판배열(asset.layout_id)을 연결로 옮긴다.
품목에만 붙은 목형·판(asset.item_id)은 쓰지 않는다 (12/17 결정).

Revision ID: e9b1f4c6a2d8
Revises: d4a7c2e8f1b6
Create Date: 2026-12-17 20:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e9b1f4c6a2d8'
down_revision: Union[str, Sequence[str], None] = 'd4a7c2e8f1b6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "layout_tool",
        sa.Column("layout_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("process_detail_id", sa.BigInteger(), nullable=True),
        sa.Column("asset_id", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_by", sa.BigInteger(), nullable=True),
        sa.Column("updated_by", sa.BigInteger(), nullable=True),
        sa.CheckConstraint("kind IN ('MD','MP','MT')", name=op.f("ck_layout_tool_kind")),
        sa.ForeignKeyConstraint(["layout_id"], ["layout.id"], name=op.f("fk_layout_tool_layout_id_layout")),
        sa.ForeignKeyConstraint(["process_detail_id"], ["process_detail.id"], name=op.f("fk_layout_tool_process_detail_id_process_detail")),
        sa.ForeignKeyConstraint(["asset_id"], ["asset.id"], name=op.f("fk_layout_tool_asset_id_asset")),
        sa.ForeignKeyConstraint(["created_by"], ["app_user.id"], name=op.f("fk_layout_tool_created_by_app_user")),
        sa.ForeignKeyConstraint(["updated_by"], ["app_user.id"], name=op.f("fk_layout_tool_updated_by_app_user")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_layout_tool")),
    )
    op.create_index(op.f("ix_layout_tool_layout_id"), "layout_tool", ["layout_id"])
    op.create_index(op.f("ix_layout_tool_asset_id"), "layout_tool", ["asset_id"])
    op.create_index(
        "uq_layout_tool_slot",
        "layout_tool",
        ["layout_id", "kind", "process_detail_id"],
        unique=True,
        postgresql_nulls_not_distinct=True,
    )
    # 지금 연결을 옮긴다: 칸마다 먼저 등록한 것 (폐기한 것 제외)
    op.execute(
        "INSERT INTO layout_tool (layout_id, kind, process_detail_id, asset_id) "
        "SELECT DISTINCT ON (layout_id, kind, d) layout_id, kind, d, id FROM ("
        "  SELECT a.layout_id, a.kind, a.id,"
        "         CASE WHEN a.kind = 'MT' THEN a.process_detail_id END AS d"
        "  FROM asset a WHERE a.layout_id IS NOT NULL AND a.status <> 'disposed'"
        ") s ORDER BY layout_id, kind, d, id"
    )


def downgrade() -> None:
    op.drop_table("layout_tool")
