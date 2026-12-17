"""금형·판 사급 (12/17): 외주 공정에 목형·박·수지판을 보내고 받는다

- asset.holder_partner_id: 지금 있는 외주처 (비면 사내)
- asset_move: 사급 출고·반납. 받는 쪽 수령 확인으로 holder가 바뀐다
- prep_task.deliver_partner_id: 박·수지판 납품처 (판을 쓰는 공정이 외주면 그 외주처)

Revision ID: d4a7c2e8f1b6
Revises: b8d3e6a1c4f7
Create Date: 2026-12-17 19:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd4a7c2e8f1b6'
down_revision: Union[str, Sequence[str], None] = 'b8d3e6a1c4f7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("asset", sa.Column("holder_partner_id", sa.BigInteger(), nullable=True))
    op.create_foreign_key(
        op.f("fk_asset_holder_partner_id_partner"), "asset", "partner", ["holder_partner_id"], ["id"]
    )
    op.create_index(op.f("ix_asset_holder_partner_id"), "asset", ["holder_partner_id"])
    op.add_column("prep_task", sa.Column("deliver_partner_id", sa.BigInteger(), nullable=True))
    op.create_foreign_key(
        op.f("fk_prep_task_deliver_partner_id_partner"),
        "prep_task",
        "partner",
        ["deliver_partner_id"],
        ["id"],
    )
    op.create_index(op.f("ix_prep_task_deliver_partner_id"), "prep_task", ["deliver_partner_id"])
    op.create_table(
        "asset_move",
        sa.Column("asset_id", sa.BigInteger(), nullable=False),
        sa.Column("outsource_order_id", sa.BigInteger(), nullable=True),
        sa.Column("from_partner_id", sa.BigInteger(), nullable=True),
        sa.Column("to_partner_id", sa.BigInteger(), nullable=True),
        sa.Column("shipped_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("received_by", sa.BigInteger(), nullable=True),
        sa.Column("is_proxy", sa.Boolean(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_by", sa.BigInteger(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_by", sa.BigInteger(), nullable=True),
        sa.CheckConstraint("status IN ('shipped', 'received', 'cancelled')", name=op.f("ck_asset_move_status")),
        sa.ForeignKeyConstraint(["asset_id"], ["asset.id"], name=op.f("fk_asset_move_asset_id_asset")),
        sa.ForeignKeyConstraint(["outsource_order_id"], ["outsource_order.id"], name=op.f("fk_asset_move_outsource_order_id_outsource_order")),
        sa.ForeignKeyConstraint(["from_partner_id"], ["partner.id"], name=op.f("fk_asset_move_from_partner_id_partner")),
        sa.ForeignKeyConstraint(["to_partner_id"], ["partner.id"], name=op.f("fk_asset_move_to_partner_id_partner")),
        sa.ForeignKeyConstraint(["received_by"], ["app_user.id"], name=op.f("fk_asset_move_received_by_app_user")),
        sa.ForeignKeyConstraint(["created_by"], ["app_user.id"], name=op.f("fk_asset_move_created_by_app_user")),
        sa.ForeignKeyConstraint(["updated_by"], ["app_user.id"], name=op.f("fk_asset_move_updated_by_app_user")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_asset_move")),
    )
    op.create_index(op.f("ix_asset_move_asset_id"), "asset_move", ["asset_id"])
    op.create_index(op.f("ix_asset_move_outsource_order_id"), "asset_move", ["outsource_order_id"])
    op.create_index(op.f("ix_asset_move_to_partner_id"), "asset_move", ["to_partner_id"])


def downgrade() -> None:
    op.drop_table("asset_move")
    op.drop_index(op.f("ix_prep_task_deliver_partner_id"), table_name="prep_task")
    op.drop_constraint(op.f("fk_prep_task_deliver_partner_id_partner"), "prep_task", type_="foreignkey")
    op.drop_column("prep_task", "deliver_partner_id")
    op.drop_index(op.f("ix_asset_holder_partner_id"), table_name="asset")
    op.drop_constraint(op.f("fk_asset_holder_partner_id_partner"), "asset", type_="foreignkey")
    op.drop_column("asset", "holder_partner_id")
