"""준비비 항목 (12/26): 세 칸(디자인비·목형비·박·수지판비) → 줄마다 항목 행(prep_fee)

준비비 항목은 코드표 「준비비 항목」(prep_kind). 처음 값: 디자인비·목형비·박·수지판비(저절로 채움),
샘플비·교정비·기타. 준비비 기준 단가·거래명세서 준비비 줄의 항목 제한(check)을 없앤다.

Revision ID: c4e9a1f27b58
Revises: b3f8d2c61e04
Create Date: 2026-12-26 03:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c4e9a1f27b58"
down_revision: str | Sequence[str] | None = "b3f8d2c61e04"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KINDS = (
    ("design", "디자인비", 10),
    ("die", "목형비", 20),
    ("plate", "박·수지판비", 30),
    ("sample", "샘플비", 40),
    ("proof", "교정비", 50),
    ("etc", "기타", 90),
)
COLS = (("design", "design_fee", 10), ("die", "die_fee", 20), ("plate", "plate_fee", 30))
LINES = (("quote_line", "quote_line_id"), ("sales_order_line", "order_line_id"))


def upgrade() -> None:
    op.create_table(
        "prep_fee",
        sa.Column("quote_line_id", sa.BigInteger(), nullable=True),
        sa.Column("order_line_id", sa.BigInteger(), nullable=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("amount", sa.Numeric(precision=14, scale=0), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.CheckConstraint(
            "(quote_line_id IS NULL) <> (order_line_id IS NULL)", name=op.f("ck_prep_fee_one_line")
        ),
        sa.ForeignKeyConstraint(
            ["order_line_id"],
            ["sales_order_line.id"],
            name=op.f("fk_prep_fee_order_line_id_sales_order_line"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["quote_line_id"],
            ["quote_line.id"],
            name=op.f("fk_prep_fee_quote_line_id_quote_line"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_prep_fee")),
        sa.UniqueConstraint("order_line_id", "kind", name="uq_prep_fee_order_kind"),
        sa.UniqueConstraint("quote_line_id", "kind", name="uq_prep_fee_quote_kind"),
    )
    op.create_index(op.f("ix_prep_fee_order_line_id"), "prep_fee", ["order_line_id"])
    op.create_index(op.f("ix_prep_fee_quote_line_id"), "prep_fee", ["quote_line_id"])
    for table, fk in LINES:
        for kind, col, seq in COLS:
            op.execute(
                f"INSERT INTO prep_fee ({fk}, kind, amount, seq) "
                f"SELECT id, '{kind}', {col}, {seq} FROM {table} WHERE {col} > 0"
            )
        for _, col, _ in COLS:
            op.drop_column(table, col)
    for code, name, order in KINDS:
        op.execute(
            "INSERT INTO code_value (type, code, name, sort_order, is_active) "
            f"VALUES ('prep_kind', '{code}', '{name}', {order}, true) ON CONFLICT DO NOTHING"
        )
    op.drop_constraint(op.f("ck_prep_rate_kind"), "prep_rate", type_="check")
    op.drop_constraint(op.f("ck_shipment_charge_prep_kind"), "shipment_charge", type_="check")


def downgrade() -> None:
    # 세 항목 밖의 준비비(샘플비 등)는 없어진다
    op.execute("DELETE FROM prep_rate WHERE kind NOT IN ('design','die','plate')")
    op.execute(
        "UPDATE shipment_charge SET prep_kind = NULL "
        "WHERE prep_kind NOT IN ('design','die','plate')"
    )
    op.create_check_constraint(
        "prep_kind",
        "shipment_charge",
        "prep_kind IS NULL OR prep_kind IN ('design','die','plate')",
    )
    op.create_check_constraint("kind", "prep_rate", "kind IN ('design','die','plate')")
    for table, fk in LINES:
        for kind, col, _ in COLS:
            op.add_column(
                table,
                sa.Column(
                    col, sa.Numeric(precision=14, scale=0), server_default="0", nullable=False
                ),
            )
            op.execute(
                f"UPDATE {table} t SET {col} = f.amount FROM prep_fee f "
                f"WHERE f.{fk} = t.id AND f.kind = '{kind}'"
            )
    op.execute("DELETE FROM code_value WHERE type = 'prep_kind'")
    op.drop_index(op.f("ix_prep_fee_quote_line_id"), table_name="prep_fee")
    op.drop_index(op.f("ix_prep_fee_order_line_id"), table_name="prep_fee")
    op.drop_table("prep_fee")
