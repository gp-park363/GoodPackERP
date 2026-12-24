"""판 먼저 구조 (12/24): 판 사양을 품목에서 판(layout)으로 옮긴다

판(layout) 머리 = 판 사양: 원지·원단 조합·싸바리, 인쇄 방식·도수·확정, 코팅·후가공, 수지판 조달,
칼사이즈(목형과 1:1)·확정. 분할 전 공정은 판의 공정 줄(routing_line.layout_id).
품목에는 박스 규격·결속·구성품·분할 뒤 공정·후가공 디자인 정보(finish_design)가 남는다.

운영 데이터가 없다 (12/24). 개발 DB의 값은 기준 판이 있는 품목만 옮기고(같은 판이면 먼저 만든
품목의 값), 나머지 시연 데이터는 [시연 데이터 다시 만들기]로 새로 만든다.

Revision ID: e5b1c7d3f9a2
Revises: d2a6b8c4e1f3
Create Date: 2026-12-24 18:00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "e5b1c7d3f9a2"
down_revision: Union[str, Sequence[str], None] = "d2a6b8c4e1f3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

MM = sa.Numeric(10, 2)
TZ = sa.DateTime(timezone=True)

# (칸, 형식) — 판으로 옮기는 칸. 판에 이미 있는 원지·원단·규격은 따로
MOVED = [
    ("production_type", sa.Text()),
    ("print_method", sa.Text()),
    ("front_colors", sa.Integer()),
    ("front_spot", sa.Integer()),
    ("back_colors", sa.Integer()),
    ("back_spot", sa.Integer()),
    ("print_confirmed_at", TZ),
    ("print_confirmed_by", sa.BigInteger()),
    ("print_requested", postgresql.JSONB()),
    ("print_confirm_reason", sa.Text()),
    ("coating", sa.Text()),
    ("finishes", sa.Text()),
    ("resin_plate_supply", sa.Text()),
    ("blank_length", MM),
    ("blank_width", MM),
    ("blank_confirmed_at", TZ),
    ("blank_confirmed_by", sa.BigInteger()),
]
ITEM_ONLY_DROP = [
    "base_sheet_item_id",
    "base_liner_item_id",
    "sheet_length",
    "sheet_width",
    "liner_length",
    "liner_width",
]


def upgrade() -> None:
    # ---------------------------------------------------------------- 판 사양 칸
    for name, type_ in MOVED:
        op.add_column("layout", sa.Column(name, type_, nullable=True))
    op.add_column(
        "layout", sa.Column("sabari", sa.Boolean(), server_default="false", nullable=False)
    )
    op.create_foreign_key(
        op.f("fk_layout_print_confirmed_by_app_user"), "layout", "app_user", ["print_confirmed_by"], ["id"]
    )
    op.create_foreign_key(
        op.f("fk_layout_blank_confirmed_by_app_user"), "layout", "app_user", ["blank_confirmed_by"], ["id"]
    )
    op.create_check_constraint(
        "print_method",
        "layout",
        "print_method IS NULL OR print_method IN ('offset','flexo','none')",
    )
    op.create_check_constraint(
        "production_type",
        "layout",
        "production_type IS NULL OR production_type IN ('paper','board','paper_board')",
    )
    op.create_check_constraint(
        "resin_plate_supply",
        "layout",
        "resin_plate_supply IS NULL OR resin_plate_supply IN ('company','partner')",
    )
    op.alter_column("layout", "sheet_length", nullable=True)
    op.alter_column("layout", "sheet_width", nullable=True)

    # 개발 DB 값 옮기기: 기준 판이 있는 품목 (같은 판이면 먼저 만든 품목)
    cols = ", ".join(f"{n} = src.{n}" for n, _ in MOVED)
    op.execute(
        f"""
        UPDATE layout SET {cols}, sabari = src.sabari
        FROM (
            SELECT DISTINCT ON (base_layout_id) *
            FROM item WHERE base_layout_id IS NOT NULL ORDER BY base_layout_id, id
        ) src
        WHERE src.base_layout_id = layout.id
        """
    )

    # ---------------------------------------------------------------- 공정 줄: 판 / 제품
    op.add_column("routing_line", sa.Column("layout_id", sa.BigInteger(), nullable=True))
    op.create_foreign_key(
        op.f("fk_routing_line_layout_id_layout"), "routing_line", "layout", ["layout_id"], ["id"]
    )
    op.create_index(op.f("ix_routing_line_layout_id"), "routing_line", ["layout_id"])
    op.alter_column("routing_line", "item_id", nullable=True)
    # 분할 전 줄은 기준 판으로 (같은 판이면 먼저 만든 품목의 줄), 나머지 품목의 분할 전 줄은 지운다
    op.execute(
        """
        WITH owner AS (
            SELECT DISTINCT ON (base_layout_id) base_layout_id AS layout_id, id AS item_id
            FROM item WHERE base_layout_id IS NOT NULL ORDER BY base_layout_id, id
        )
        UPDATE routing_line r SET layout_id = owner.layout_id, item_id = NULL
        FROM owner, process p
        WHERE r.item_id = owner.item_id AND p.code = r.process_code AND NOT p.after_split
        """
    )
    op.execute(
        """
        DELETE FROM routing_line r USING process p
        WHERE r.item_id IS NOT NULL AND p.code = r.process_code AND NOT p.after_split
        """
    )
    op.create_unique_constraint(op.f("uq_routing_line_layout_id"), "routing_line", ["layout_id", "seq"])
    op.create_check_constraint(
        "owner", "routing_line", "(item_id IS NULL) <> (layout_id IS NULL)"
    )

    # ---------------------------------------------------------------- 품목
    op.add_column("item", sa.Column("finish_design", sa.Text(), nullable=True))
    for ck in ("liner_size", "print_method", "production_type", "resin_plate_supply"):
        op.drop_constraint(op.f(f"ck_item_{ck}"), "item", type_="check")
    for name, _ in MOVED:
        op.drop_column("item", name)
    op.drop_column("item", "sabari")
    for name in ITEM_ONLY_DROP:
        op.drop_column("item", name)


def downgrade() -> None:
    op.add_column("item", sa.Column("sabari", sa.Boolean(), server_default="false"))
    for name, type_ in MOVED:
        op.add_column("item", sa.Column(name, type_, nullable=True))
    op.add_column("item", sa.Column("base_sheet_item_id", sa.BigInteger(), nullable=True))
    op.add_column("item", sa.Column("base_liner_item_id", sa.BigInteger(), nullable=True))
    for name in ("sheet_length", "sheet_width", "liner_length", "liner_width"):
        op.add_column("item", sa.Column(name, sa.Integer(), nullable=True))
    op.create_foreign_key(
        op.f("fk_item_base_sheet_item_id_item"), "item", "item", ["base_sheet_item_id"], ["id"]
    )
    op.create_foreign_key(
        op.f("fk_item_base_liner_item_id_item"), "item", "item", ["base_liner_item_id"], ["id"]
    )
    op.create_foreign_key(
        op.f("fk_item_print_confirmed_by_app_user"), "item", "app_user", ["print_confirmed_by"], ["id"]
    )
    op.create_foreign_key(
        op.f("fk_item_blank_confirmed_by_app_user"), "item", "app_user", ["blank_confirmed_by"], ["id"]
    )
    cols = ", ".join(f"{n} = l.{n}" for n, _ in MOVED)
    op.execute(
        f"""
        UPDATE item SET {cols}, sabari = l.sabari,
            base_sheet_item_id = l.sheet_item_id, base_liner_item_id = l.liner_item_id,
            sheet_length = l.sheet_length, sheet_width = l.sheet_width,
            liner_length = l.liner_length, liner_width = l.liner_width
        FROM layout l WHERE item.base_layout_id = l.id
        """
    )
    op.create_check_constraint(
        "liner_size", "item", "(liner_length IS NULL) = (liner_width IS NULL)"
    )
    op.create_check_constraint(
        "print_method",
        "item",
        "print_method IS NULL OR print_method IN ('offset','flexo','none')",
    )
    op.create_check_constraint(
        "production_type",
        "item",
        "production_type IS NULL OR production_type IN ('paper','board','paper_board')",
    )
    op.create_check_constraint(
        "resin_plate_supply",
        "item",
        "resin_plate_supply IS NULL OR resin_plate_supply IN ('company','partner')",
    )
    op.drop_column("item", "finish_design")

    # 판 공정 줄 → 그 판을 기준 판으로 쓰는 품목마다 복사
    op.drop_constraint(op.f("ck_routing_line_owner"), "routing_line", type_="check")
    op.drop_constraint(op.f("uq_routing_line_layout_id"), "routing_line", type_="unique")
    op.execute(
        """
        INSERT INTO routing_line (item_id, seq, process_code, process_detail_id, is_outsourced,
            partner_id, asset_id, loss_rate, lead_time_days, note, created_at, updated_at)
        SELECT i.id, r.seq, r.process_code, r.process_detail_id, r.is_outsourced, r.partner_id,
            r.asset_id, r.loss_rate, r.lead_time_days, r.note, r.created_at, r.updated_at
        FROM routing_line r JOIN item i ON i.base_layout_id = r.layout_id
        """
    )
    op.execute("DELETE FROM routing_line WHERE layout_id IS NOT NULL")
    op.drop_index(op.f("ix_routing_line_layout_id"), table_name="routing_line")
    op.drop_constraint(op.f("fk_routing_line_layout_id_layout"), "routing_line", type_="foreignkey")
    op.drop_column("routing_line", "layout_id")
    op.alter_column("routing_line", "item_id", nullable=False)

    op.execute("UPDATE layout SET sheet_length = 0 WHERE sheet_length IS NULL")
    op.execute("UPDATE layout SET sheet_width = 0 WHERE sheet_width IS NULL")
    op.alter_column("layout", "sheet_length", nullable=False)
    op.alter_column("layout", "sheet_width", nullable=False)
    for ck in ("print_method", "production_type", "resin_plate_supply"):
        op.drop_constraint(op.f(f"ck_layout_{ck}"), "layout", type_="check")
    op.drop_constraint(op.f("fk_layout_print_confirmed_by_app_user"), "layout", type_="foreignkey")
    op.drop_constraint(op.f("fk_layout_blank_confirmed_by_app_user"), "layout", type_="foreignkey")
    for name, _ in MOVED:
        op.drop_column("layout", name)
    op.drop_column("layout", "sabari")
