"""box_cals 단가를 담을 칸과 표 (12/31, 가이드 1단계): 공정 단가 조건·구간, 전지 크기, 설비 판형

칸만 더한다. 비어 있으면 지금과 같고, 계산에는 3단계부터 쓴다.

Revision ID: b3d5f7a9c1e4
Revises: a2c4e6b8d0f3
Create Date: 2026-12-31 11:30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b3d5f7a9c1e4"
down_revision: str | Sequence[str] | None = "a2c4e6b8d0f3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MONEY = sa.Numeric(14, 0)
UNIT_PRICE = sa.Numeric(14, 4)
RATE = sa.Numeric(9, 6)

RATE_CHECKS = {
    "press": "press IS NULL OR press IN ('dg','hl','out')",
    "material": "material IS NULL OR material IN ('paper','board','mama')",
    "ply": "ply IS NULL OR ply IN ('single','double')",
    "tier_basis": "tier_basis IN ('sheet','ream','area')",
}
PRINT_TABLES = ("quote_option", "layout")


def _rate_columns() -> list[sa.Column]:
    return [
        sa.Column("press", sa.Text(), nullable=True),
        sa.Column("material", sa.Text(), nullable=True),
        sa.Column("flutes", sa.Text(), nullable=True),
        sa.Column("ply", sa.Text(), nullable=True),
        sa.Column("up_from", sa.Integer(), nullable=True),
        sa.Column("up_to", sa.Integer(), nullable=True),
        sa.Column("printed", sa.Boolean(), nullable=True),
        sa.Column("min_unit", UNIT_PRICE, nullable=True),
        sa.Column("setup_fee", MONEY, server_default="0", nullable=False),
        sa.Column("spot_fee", MONEY, server_default="0", nullable=False),
        sa.Column("special_fee", MONEY, server_default="0", nullable=False),
        sa.Column("equiv_colors", sa.Integer(), nullable=True),
        sa.Column("spot_only_min", sa.Text(), nullable=True),
        sa.Column("tier_basis", sa.Text(), server_default="sheet", nullable=False),
        sa.Column("tier_linear", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("needs_price", sa.Boolean(), server_default="false", nullable=False),
    ]


def _sheet_columns() -> list[sa.Column]:
    return [
        sa.Column("discount_rate", RATE, nullable=True),
        sa.Column("order_unit", sa.Integer(), nullable=True),
        sa.Column("variant_margin", sa.Integer(), nullable=True),
        sa.Column("oversize_rate", RATE, nullable=True),
    ]


def _audit_columns() -> list[sa.Column]:
    now = sa.text("now()")
    return [
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("created_by", sa.BigInteger(), nullable=True),
        sa.Column("updated_by", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
    ]


def _user_keys(table: str) -> list[sa.ForeignKeyConstraint]:
    return [
        sa.ForeignKeyConstraint([col], ["app_user.id"], name=op.f(f"fk_{table}_{col}_app_user"))
        for col in ("created_by", "updated_by")
    ]


def _print_check(methods: str) -> None:
    for table in PRINT_TABLES:
        name = op.f(f"ck_{table}_print_method")
        op.drop_constraint(name, table, type_="check")
        op.create_check_constraint(
            name, table, f"print_method IS NULL OR print_method IN ({methods})"
        )


def upgrade() -> None:
    for col in _rate_columns():
        op.add_column("process_rate", col)
    for key, rule in RATE_CHECKS.items():
        op.create_check_constraint(op.f(f"ck_process_rate_{key}"), "process_rate", rule)
    op.create_table(
        "process_rate_tier",
        sa.Column("rate_id", sa.BigInteger(), nullable=False),
        sa.Column("start", UNIT_PRICE, nullable=False),
        sa.Column("unit_price", UNIT_PRICE, nullable=False),
        sa.Column("min_unit", UNIT_PRICE, nullable=True),
        *_audit_columns(),
        sa.ForeignKeyConstraint(
            ["rate_id"],
            ["process_rate.id"],
            name=op.f("fk_process_rate_tier_rate_id_process_rate"),
            ondelete="CASCADE",
        ),
        *_user_keys("process_rate_tier"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_process_rate_tier")),
        sa.UniqueConstraint("rate_id", "start", name=op.f("uq_process_rate_tier_rate_id")),
    )
    op.create_index(op.f("ix_process_rate_tier_rate_id"), "process_rate_tier", ["rate_id"])

    for col in _sheet_columns():
        op.add_column("sheet_price", col)
    op.create_table(
        "sheet_price_size",
        sa.Column("price_id", sa.BigInteger(), nullable=False),
        sa.Column("sheet_length", sa.Integer(), nullable=False),
        sa.Column("sheet_width", sa.Integer(), nullable=False),
        sa.Column("no_flip", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("ream_price", UNIT_PRICE, nullable=True),
        *_audit_columns(),
        sa.ForeignKeyConstraint(
            ["price_id"],
            ["sheet_price.id"],
            name=op.f("fk_sheet_price_size_price_id_sheet_price"),
            ondelete="CASCADE",
        ),
        *_user_keys("sheet_price_size"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sheet_price_size")),
    )
    op.create_index(op.f("ix_sheet_price_size_price_id"), "sheet_price_size", ["price_id"])

    op.add_column("equipment", sa.Column("press", sa.Text(), nullable=True))
    op.create_check_constraint(
        op.f("ck_equipment_press"), "equipment", "press IS NULL OR press IN ('dg','hl')"
    )
    _print_check("'offset','flexo','uv','none'")


def downgrade() -> None:
    _print_check("'offset','flexo','none'")
    op.drop_constraint(op.f("ck_equipment_press"), "equipment", type_="check")
    op.drop_column("equipment", "press")
    op.drop_table("sheet_price_size")
    for col in _sheet_columns():
        op.drop_column("sheet_price", col.name)
    op.drop_table("process_rate_tier")
    for key in RATE_CHECKS:
        op.drop_constraint(op.f(f"ck_process_rate_{key}"), "process_rate", type_="check")
    for col in _rate_columns():
        op.drop_column("process_rate", col.name)
