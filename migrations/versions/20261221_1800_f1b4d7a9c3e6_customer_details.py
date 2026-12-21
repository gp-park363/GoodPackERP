"""고객 담당·납품 주소·계좌·관리 담당(여러 개), 마감일 (12/21 기준정보 회의)

- customer_contact, customer_address, customer_account, customer_manager 추가
- customer.closing_day: 25일 / 말일
- 지금 있는 담당자(+전화)·납품장소는 각각 첫 담당·첫 납품 주소로 옮기고 두 칸은 없앤다

Revision ID: f1b4d7a9c3e6
Revises: e8a2c4d6f0b3
Create Date: 2026-12-21 18:00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f1b4d7a9c3e6"
down_revision: Union[str, Sequence[str], None] = "e8a2c4d6f0b3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _table(name: str, *cols: sa.SchemaItem) -> None:
    now = sa.text("now()")
    op.create_table(
        name,
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("customer_id", sa.BigInteger(), nullable=False),
        *cols,
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
        sa.Column("created_by", sa.BigInteger(), nullable=True),
        sa.Column("updated_by", sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{name}")),
        sa.ForeignKeyConstraint(
            ["customer_id"], ["customer.id"], name=op.f(f"fk_{name}_customer_id_customer")
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["app_user.id"], name=op.f(f"fk_{name}_created_by_app_user")
        ),
        sa.ForeignKeyConstraint(
            ["updated_by"], ["app_user.id"], name=op.f(f"fk_{name}_updated_by_app_user")
        ),
    )
    op.create_index(op.f(f"ix_{name}_customer_id"), name, ["customer_id"])


def _text(name: str, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.Text(), nullable=nullable)


def upgrade() -> None:
    op.add_column("customer", _text("closing_day"))
    op.create_check_constraint(
        op.f("ck_customer_closing_day"), "customer", "closing_day IN ('25','end')"
    )
    _table(
        "customer_contact",
        _text("name", False), _text("duty"), _text("phone"), _text("email"), _text("note"),
    )  # fmt: skip
    _table(
        "customer_address",
        _text("kind"),
        _text("address", False),
        _text("contact_name"),
        _text("phone"),
        _text("forklift"),
        sa.Column("max_truck_ton", sa.Numeric(5, 1), nullable=True),
        _text("lunch_start"),
        _text("lunch_end"),
        _text("receive_start"),
        _text("receive_end"),
        _text("note"),
        sa.CheckConstraint("forklift IN ('yes','no')", name=op.f("ck_customer_address_forklift")),
    )
    _table(
        "customer_account",
        _text("bank", False), _text("account_no", False), _text("holder"), _text("note"),
    )  # fmt: skip
    _table(
        "customer_manager",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"], ["app_user.id"], name=op.f("fk_customer_manager_user_id_app_user")
        ),
        sa.UniqueConstraint("customer_id", "user_id", name=op.f("uq_customer_manager_customer_id")),
    )
    op.create_index(op.f("ix_customer_manager_user_id"), "customer_manager", ["user_id"])

    op.execute(
        "INSERT INTO customer_contact (customer_id, name, phone, created_by, updated_by) "
        "SELECT id, btrim(contact_name), phone, created_by, updated_by FROM customer "
        "WHERE btrim(contact_name) <> '' ORDER BY id"
    )
    op.execute(
        "INSERT INTO customer_address (customer_id, address, created_by, updated_by) "
        r"SELECT id, btrim(regexp_replace(delivery_place, '\s+', ' ', 'g')), created_by, updated_by "
        "FROM customer WHERE btrim(delivery_place) <> '' ORDER BY id"
    )
    op.drop_column("customer", "delivery_place")
    op.drop_column("customer", "contact_name")


def downgrade() -> None:
    """고객마다 첫 담당·첫 납품 주소만 되돌아간다. 계좌·관리 담당·나머지 줄은 없어진다."""
    op.add_column("customer", _text("contact_name"))
    op.add_column("customer", _text("delivery_place"))
    for col, table, src in (
        ("contact_name", "customer_contact", "name"),
        ("delivery_place", "customer_address", "address"),
    ):
        op.execute(
            f"UPDATE customer c SET {col} = (SELECT x.{src} FROM {table} x "
            "WHERE x.customer_id = c.id ORDER BY x.id LIMIT 1)"
        )
    for table in ("customer_manager", "customer_account", "customer_address", "customer_contact"):
        op.drop_table(table)
    op.drop_constraint(op.f("ck_customer_closing_day"), "customer", type_="check")
    op.drop_column("customer", "closing_day")
