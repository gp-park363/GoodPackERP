"""파렛트·포장 실적 (12/23): 파렛트 종류(기준정보)·입출고(pallet_move)·포장 파렛트(pack_pallet),
파렛트 권한(생산관리·생산출하·기준정보 관리자)

Revision ID: c3a9e5f1d7b2
Revises: 5b8e1c2d9f30
Create Date: 2026-12-23 10:00:00

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "c3a9e5f1d7b2"
down_revision: Union[str, Sequence[str], None] = "5b8e1c2d9f30"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PERM = "production.pallet.edit"
ROLES = ("planning", "shipping", "masterdata_admin")


def _audit() -> list[sa.Column]:
    return [
        sa.Column("created_by", sa.BigInteger(), nullable=True),
        sa.Column("updated_by", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    ]


def _audit_fks(table: str) -> list[sa.ForeignKeyConstraint]:
    return [
        sa.ForeignKeyConstraint(
            ["created_by"], ["app_user.id"], name=op.f(f"fk_{table}_created_by_app_user")
        ),
        sa.ForeignKeyConstraint(
            ["updated_by"], ["app_user.id"], name=op.f(f"fk_{table}_updated_by_app_user")
        ),
    ]


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "pallet_type",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=True),
        sa.Column("material", sa.Text(), nullable=True),
        sa.Column("length", sa.Integer(), nullable=True),
        sa.Column("width", sa.Integer(), nullable=True),
        sa.Column("height", sa.Integer(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        *_audit(),
        sa.CheckConstraint(
            "material IS NULL OR material IN ('wood','plastic','paper','steel')",
            name=op.f("ck_pallet_type_material"),
        ),
        *_audit_fks("pallet_type"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_pallet_type")),
        sa.UniqueConstraint("code", name=op.f("uq_pallet_type_code")),
    )
    op.create_table(
        "pallet_move",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("pallet_type_id", sa.BigInteger(), nullable=False),
        sa.Column("moved_on", sa.Date(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.Column("partner_id", sa.BigInteger(), nullable=True),
        sa.Column("work_order_id", sa.BigInteger(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        *_audit(),
        sa.CheckConstraint(
            "kind IN ('in', 'out', 'use', 'adjust')", name=op.f("ck_pallet_move_kind")
        ),
        sa.CheckConstraint("kind = 'adjust' OR qty > 0", name=op.f("ck_pallet_move_qty")),
        *_audit_fks("pallet_move"),
        sa.ForeignKeyConstraint(
            ["pallet_type_id"],
            ["pallet_type.id"],
            name=op.f("fk_pallet_move_pallet_type_id_pallet_type"),
        ),
        sa.ForeignKeyConstraint(
            ["partner_id"], ["partner.id"], name=op.f("fk_pallet_move_partner_id_partner")
        ),
        sa.ForeignKeyConstraint(
            ["work_order_id"],
            ["work_order.id"],
            name=op.f("fk_pallet_move_work_order_id_work_order"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_pallet_move")),
    )
    op.create_index(op.f("ix_pallet_move_pallet_type_id"), "pallet_move", ["pallet_type_id"])
    op.create_index(op.f("ix_pallet_move_work_order_id"), "pallet_move", ["work_order_id"])
    op.create_table(
        "pack_pallet",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("work_order_id", sa.BigInteger(), nullable=False),
        sa.Column("result_id", sa.BigInteger(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("item_id", sa.BigInteger(), nullable=False),
        sa.Column("pallet_type_id", sa.BigInteger(), nullable=False),
        sa.Column("box_qty", sa.Integer(), nullable=False),
        sa.Column("boxes", sa.Integer(), nullable=False),
        sa.Column("loose", sa.Integer(), nullable=False),
        sa.Column("qty", sa.Numeric(14, 3), nullable=False),
        sa.Column("length", sa.Integer(), nullable=False),
        sa.Column("width", sa.Integer(), nullable=False),
        sa.Column("height", sa.Integer(), nullable=False),
        *_audit(),
        *_audit_fks("pack_pallet"),
        sa.ForeignKeyConstraint(
            ["work_order_id"],
            ["work_order.id"],
            name=op.f("fk_pack_pallet_work_order_id_work_order"),
        ),
        sa.ForeignKeyConstraint(
            ["result_id"], ["work_result.id"], name=op.f("fk_pack_pallet_result_id_work_result")
        ),
        sa.ForeignKeyConstraint(["item_id"], ["item.id"], name=op.f("fk_pack_pallet_item_id_item")),
        sa.ForeignKeyConstraint(
            ["pallet_type_id"],
            ["pallet_type.id"],
            name=op.f("fk_pack_pallet_pallet_type_id_pallet_type"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_pack_pallet")),
        sa.UniqueConstraint("code", name=op.f("uq_pack_pallet_code")),
    )
    op.create_index(op.f("ix_pack_pallet_work_order_id"), "pack_pallet", ["work_order_id"])
    op.create_index(op.f("ix_pack_pallet_result_id"), "pack_pallet", ["result_id"])
    for r in ROLES:
        op.execute(
            sa.text(
                "INSERT INTO role_permission (role_code, permission) "
                "SELECT :r, :p WHERE :r IN (SELECT code FROM role) ON CONFLICT DO NOTHING"
            ).bindparams(r=r, p=PERM)
        )


def downgrade() -> None:
    """Downgrade schema."""
    op.execute(sa.text("DELETE FROM role_permission WHERE permission = :p").bindparams(p=PERM))
    op.drop_index(op.f("ix_pack_pallet_result_id"), table_name="pack_pallet")
    op.drop_index(op.f("ix_pack_pallet_work_order_id"), table_name="pack_pallet")
    op.drop_table("pack_pallet")
    op.drop_index(op.f("ix_pallet_move_work_order_id"), table_name="pallet_move")
    op.drop_index(op.f("ix_pallet_move_pallet_type_id"), table_name="pallet_move")
    op.drop_table("pallet_move")
    op.drop_table("pallet_type")
