"""견적 시트의 새 칸과 표 (box_cals 견적 이식 7-1, 가이드 5.7)

칼사이즈·배치, 뒤 원지·특별색, 포장, 구간마다 운송비, 부속·속지, 계산 근거. 더하기만 한다.

Revision ID: f8b0d2e4a6c9
Revises: e6a8c0d2f4b7
Create Date: 2026-12-31 23:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "f8b0d2e4a6c9"
down_revision: str | Sequence[str] | None = "e6a8c0d2f4b7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# 더한 칸의 값 제한 (칸을 지우면 함께 없어진다)
CHECKS = {
    "quote": {"valid_kind": "valid_kind IN ('price','month','date')"},
    "quote_box": {"pad_grain": "pad_grain IN ('length','width')"},
    "quote_option": {
        "back_method": "back_method IN ('offset','flexo','uv')",
        "press": "press IN ('dg','hl')",
        "ratio_basis": "ratio_basis IN ('area')",
        "sheet_basis": "sheet_basis IN ('spare','order')",
    },
    "quote_option_process": {"custom_basis": "custom_basis IN ('sheet','ea')"},
    "material_price": {"basis": "basis IN ('ea','sheet','fixed')"},
}


def upgrade() -> None:
    op.create_table(
        "quote_option_extra",
        sa.Column("option_id", sa.BigInteger(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("item_id", sa.BigInteger(), nullable=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("basis", sa.Text(), nullable=False),
        sa.Column("unit_price", sa.Numeric(precision=14, scale=4), nullable=False),
        sa.Column("part_id", sa.BigInteger(), nullable=True),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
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
        sa.CheckConstraint(
            "basis IN ('fixed','ea','sheet','pack')", name=op.f("ck_quote_option_extra_basis")
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["app_user.id"], name=op.f("fk_quote_option_extra_created_by_app_user")
        ),
        sa.ForeignKeyConstraint(
            ["item_id"], ["item.id"], name=op.f("fk_quote_option_extra_item_id_item")
        ),
        sa.ForeignKeyConstraint(
            ["option_id"],
            ["quote_option.id"],
            name=op.f("fk_quote_option_extra_option_id_quote_option"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["part_id"], ["item.id"], name=op.f("fk_quote_option_extra_part_id_item")
        ),
        sa.ForeignKeyConstraint(
            ["updated_by"], ["app_user.id"], name=op.f("fk_quote_option_extra_updated_by_app_user")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_quote_option_extra")),
    )
    op.create_index(
        op.f("ix_quote_option_extra_option_id"), "quote_option_extra", ["option_id"], unique=False
    )
    op.create_table(
        "quote_option_freight",
        sa.Column("option_id", sa.BigInteger(), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.Column("pallets", sa.Integer(), nullable=True),
        sa.Column("amount", sa.Numeric(precision=14, scale=0), nullable=False),
        sa.Column("override", sa.Numeric(precision=14, scale=0), nullable=True),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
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
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["app_user.id"],
            name=op.f("fk_quote_option_freight_created_by_app_user"),
        ),
        sa.ForeignKeyConstraint(
            ["option_id"],
            ["quote_option.id"],
            name=op.f("fk_quote_option_freight_option_id_quote_option"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["updated_by"],
            ["app_user.id"],
            name=op.f("fk_quote_option_freight_updated_by_app_user"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_quote_option_freight")),
        sa.UniqueConstraint("option_id", "qty", name=op.f("uq_quote_option_freight_option_id")),
    )
    op.create_index(
        op.f("ix_quote_option_freight_option_id"),
        "quote_option_freight",
        ["option_id"],
        unique=False,
    )
    op.create_table(
        "quote_option_pad",
        sa.Column("option_id", sa.BigInteger(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("item_id", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("per_box", sa.Integer(), nullable=False),
        sa.Column("unit_price", sa.Numeric(precision=14, scale=4), nullable=False),
        sa.Column("sheet_item_id", sa.BigInteger(), nullable=True),
        sa.Column("length", sa.Integer(), nullable=True),
        sa.Column("width", sa.Integer(), nullable=True),
        sa.Column("up", sa.Integer(), nullable=True),
        sa.Column("sheet_length", sa.Integer(), nullable=True),
        sa.Column("sheet_width", sa.Integer(), nullable=True),
        sa.Column("sheet_price", sa.Numeric(precision=14, scale=4), nullable=False),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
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
        sa.CheckConstraint("source IN ('make','buy')", name=op.f("ck_quote_option_pad_source")),
        sa.ForeignKeyConstraint(
            ["created_by"], ["app_user.id"], name=op.f("fk_quote_option_pad_created_by_app_user")
        ),
        sa.ForeignKeyConstraint(
            ["item_id"], ["item.id"], name=op.f("fk_quote_option_pad_item_id_item")
        ),
        sa.ForeignKeyConstraint(
            ["option_id"],
            ["quote_option.id"],
            name=op.f("fk_quote_option_pad_option_id_quote_option"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["sheet_item_id"], ["item.id"], name=op.f("fk_quote_option_pad_sheet_item_id_item")
        ),
        sa.ForeignKeyConstraint(
            ["updated_by"], ["app_user.id"], name=op.f("fk_quote_option_pad_updated_by_app_user")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_quote_option_pad")),
    )
    op.create_index(
        op.f("ix_quote_option_pad_option_id"), "quote_option_pad", ["option_id"], unique=False
    )
    op.add_column("material_price", sa.Column("basis", sa.Text(), nullable=True))
    op.add_column("prep_fee", sa.Column("name", sa.Text(), nullable=True))
    op.add_column("quote", sa.Column("address_id", sa.BigInteger(), nullable=True))
    op.add_column("quote", sa.Column("valid_kind", sa.Text(), nullable=True))
    op.create_foreign_key(
        op.f("fk_quote_address_id_customer_address"),
        "quote",
        "customer_address",
        ["address_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.add_column("quote_box", sa.Column("material", sa.Text(), nullable=True))
    op.add_column("quote_box", sa.Column("back_item_id", sa.BigInteger(), nullable=True))
    op.add_column("quote_box", sa.Column("grid_cols", sa.Integer(), nullable=True))
    op.add_column("quote_box", sa.Column("grid_rows", sa.Integer(), nullable=True))
    op.add_column("quote_box", sa.Column("turned", sa.Boolean(), nullable=True))
    op.add_column("quote_box", sa.Column("blank_length", sa.Integer(), nullable=True))
    op.add_column("quote_box", sa.Column("blank_width", sa.Integer(), nullable=True))
    op.add_column("quote_box", sa.Column("pad_grain", sa.Text(), nullable=True))
    op.create_foreign_key(
        op.f("fk_quote_box_back_item_id_item"), "quote_box", "item", ["back_item_id"], ["id"]
    )
    op.add_column(
        "quote_option", sa.Column("plate_fixed", sa.Numeric(precision=14, scale=4), nullable=True)
    )
    op.add_column("quote_option", sa.Column("back_item_id", sa.BigInteger(), nullable=True))
    op.add_column(
        "quote_option",
        sa.Column(
            "back_price", sa.Numeric(precision=14, scale=4), server_default="0", nullable=False
        ),
    )
    op.add_column("quote_option", sa.Column("back_length", sa.Integer(), nullable=True))
    op.add_column("quote_option", sa.Column("back_width", sa.Integer(), nullable=True))
    op.add_column("quote_option", sa.Column("front_special", sa.Integer(), nullable=True))
    op.add_column("quote_option", sa.Column("back_special", sa.Integer(), nullable=True))
    op.add_column("quote_option", sa.Column("back_method", sa.Text(), nullable=True))
    op.add_column("quote_option", sa.Column("press", sa.Text(), nullable=True))
    op.add_column("quote_option", sa.Column("grid_cols", sa.Integer(), nullable=True))
    op.add_column("quote_option", sa.Column("grid_rows", sa.Integer(), nullable=True))
    op.add_column("quote_option", sa.Column("turned", sa.Boolean(), nullable=True))
    op.add_column("quote_option", sa.Column("blank_length", sa.Integer(), nullable=True))
    op.add_column("quote_option", sa.Column("blank_width", sa.Integer(), nullable=True))
    op.add_column(
        "quote_option",
        sa.Column(
            "nest", postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), nullable=True
        ),
    )
    op.add_column("quote_option", sa.Column("ratio_basis", sa.Text(), nullable=True))
    op.add_column("quote_option", sa.Column("sheet_basis", sa.Text(), nullable=True))
    op.add_column(
        "quote_option",
        sa.Column(
            "sheet_extra", postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), nullable=True
        ),
    )
    op.add_column("quote_option", sa.Column("base_item_id", sa.BigInteger(), nullable=True))
    op.create_foreign_key(
        op.f("fk_quote_option_base_item_id_item"), "quote_option", "item", ["base_item_id"], ["id"]
    )
    op.create_foreign_key(
        op.f("fk_quote_option_back_item_id_item"), "quote_option", "item", ["back_item_id"], ["id"]
    )
    op.add_column("quote_option_box", sa.Column("bundle_qty", sa.Integer(), nullable=True))
    op.add_column("quote_option_box", sa.Column("pallet_bundles", sa.Integer(), nullable=True))
    op.add_column(
        "quote_option_process",
        sa.Column("on_back", sa.Boolean(), server_default="false", nullable=False),
    )
    op.add_column("quote_option_process", sa.Column("custom_name", sa.Text(), nullable=True))
    op.add_column("quote_option_process", sa.Column("custom_basis", sa.Text(), nullable=True))
    op.add_column(
        "quote_option_tier",
        sa.Column(
            "detail", postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), nullable=True
        ),
    )
    for table, rules in CHECKS.items():
        for name, rule in rules.items():
            op.create_check_constraint(op.f(f"ck_{table}_{name}"), table, rule)


def downgrade() -> None:
    op.drop_column("quote_option_tier", "detail")
    op.drop_column("quote_option_process", "custom_basis")
    op.drop_column("quote_option_process", "custom_name")
    op.drop_column("quote_option_process", "on_back")
    op.drop_column("quote_option_box", "pallet_bundles")
    op.drop_column("quote_option_box", "bundle_qty")
    op.drop_constraint(
        op.f("fk_quote_option_back_item_id_item"), "quote_option", type_="foreignkey"
    )
    op.drop_constraint(
        op.f("fk_quote_option_base_item_id_item"), "quote_option", type_="foreignkey"
    )
    op.drop_column("quote_option", "base_item_id")
    op.drop_column("quote_option", "sheet_extra")
    op.drop_column("quote_option", "sheet_basis")
    op.drop_column("quote_option", "ratio_basis")
    op.drop_column("quote_option", "nest")
    op.drop_column("quote_option", "blank_width")
    op.drop_column("quote_option", "blank_length")
    op.drop_column("quote_option", "turned")
    op.drop_column("quote_option", "grid_rows")
    op.drop_column("quote_option", "grid_cols")
    op.drop_column("quote_option", "press")
    op.drop_column("quote_option", "back_method")
    op.drop_column("quote_option", "back_special")
    op.drop_column("quote_option", "front_special")
    op.drop_column("quote_option", "back_width")
    op.drop_column("quote_option", "back_length")
    op.drop_column("quote_option", "back_price")
    op.drop_column("quote_option", "back_item_id")
    op.drop_column("quote_option", "plate_fixed")
    op.drop_constraint(op.f("fk_quote_box_back_item_id_item"), "quote_box", type_="foreignkey")
    op.drop_column("quote_box", "pad_grain")
    op.drop_column("quote_box", "blank_width")
    op.drop_column("quote_box", "blank_length")
    op.drop_column("quote_box", "turned")
    op.drop_column("quote_box", "grid_rows")
    op.drop_column("quote_box", "grid_cols")
    op.drop_column("quote_box", "back_item_id")
    op.drop_column("quote_box", "material")
    op.drop_constraint(op.f("fk_quote_address_id_customer_address"), "quote", type_="foreignkey")
    op.drop_column("quote", "valid_kind")
    op.drop_column("quote", "address_id")
    op.drop_column("prep_fee", "name")
    op.drop_column("material_price", "basis")
    op.drop_index(op.f("ix_quote_option_pad_option_id"), table_name="quote_option_pad")
    op.drop_table("quote_option_pad")
    op.drop_index(op.f("ix_quote_option_freight_option_id"), table_name="quote_option_freight")
    op.drop_table("quote_option_freight")
    op.drop_index(op.f("ix_quote_option_extra_option_id"), table_name="quote_option_extra")
    op.drop_table("quote_option_extra")
