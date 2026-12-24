"""준비비 세 칸 (12/24): 디자인비·목형비·박·수지판비를 견적에서 한 번 정하고 수주·거래명세서로

- prep_rate: 준비비 기준 단가 (영업). 없으면 0원
- quote_line: design_fee·die_fee·plate_fee (prep_cost = 합), prep_manual
- sales_order_line: 세 칸 + 청구 방식, 수주할 때의 사양 차수(spec_rev, 재수주 비교)
- shipment_charge: 어느 수주 줄의 어느 준비비를 청구했는지 (order_line_id, prep_kind)

운영 데이터가 없다. 견적 줄의 지금 준비 비용은 디자인비로 옮긴다.

Revision ID: f1c3a5e7b9d2
Revises: e5b1c7d3f9a2
Create Date: 2026-12-24 20:00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f1c3a5e7b9d2"
down_revision: Union[str, Sequence[str], None] = "e5b1c7d3f9a2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

MONEY = sa.Numeric(14, 0)
FEES = ("design_fee", "die_fee", "plate_fee")


def _money(name: str) -> sa.Column:
    return sa.Column(name, MONEY, nullable=False, server_default="0")


def upgrade() -> None:
    op.create_table(
        "prep_rate",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("amount", MONEY, nullable=False),
        sa.Column("valid_from", sa.Date()),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("note", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("created_by", sa.BigInteger(), sa.ForeignKey("app_user.id", name="fk_prep_rate_created_by_app_user")),
        sa.Column("updated_by", sa.BigInteger(), sa.ForeignKey("app_user.id", name="fk_prep_rate_updated_by_app_user")),
        sa.CheckConstraint("kind IN ('design','die','plate')", name="kind"),
    )  # fmt: skip
    op.create_index("ix_prep_rate_kind", "prep_rate", ["kind"])

    for name in FEES:
        op.add_column("quote_line", _money(name))
    op.add_column(
        "quote_line",
        sa.Column("prep_manual", sa.Boolean(), nullable=False, server_default="false"),
    )
    op.execute("UPDATE quote_line SET design_fee = prep_cost")

    for name in FEES:
        op.add_column("sales_order_line", _money(name))
    op.add_column(
        "sales_order_line",
        sa.Column("prep_billing", sa.Text(), nullable=False, server_default="separate"),
    )
    op.add_column("sales_order_line", sa.Column("spec_rev", sa.Integer()))
    op.create_check_constraint(
        "prep_billing",
        "sales_order_line",
        "prep_billing IN ('separate','included','free')",
    )

    op.add_column(
        "shipment_charge",
        sa.Column(
            "order_line_id",
            sa.BigInteger(),
            sa.ForeignKey(
                "sales_order_line.id", name="fk_shipment_charge_order_line_id_sales_order_line"
            ),
        ),
    )
    op.add_column("shipment_charge", sa.Column("prep_kind", sa.Text()))
    op.create_index("ix_shipment_charge_order_line_id", "shipment_charge", ["order_line_id"])
    op.create_check_constraint(
        "prep_kind",
        "shipment_charge",
        "prep_kind IS NULL OR prep_kind IN ('design','die','plate')",
    )


def downgrade() -> None:
    op.drop_constraint("prep_kind", "shipment_charge", type_="check")
    op.drop_index("ix_shipment_charge_order_line_id", table_name="shipment_charge")
    op.drop_column("shipment_charge", "prep_kind")
    op.drop_column("shipment_charge", "order_line_id")
    op.drop_constraint("prep_billing", "sales_order_line", type_="check")
    for name in ("spec_rev", "prep_billing", *FEES):
        op.drop_column("sales_order_line", name)
    for name in ("prep_manual", *FEES):
        op.drop_column("quote_line", name)
    op.drop_index("ix_prep_rate_kind", table_name="prep_rate")
    op.drop_table("prep_rate")
