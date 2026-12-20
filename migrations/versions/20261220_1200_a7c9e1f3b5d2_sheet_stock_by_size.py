"""원지·원단 코드에서 장·폭을 빼고 재고를 코드 + 장 + 폭으로 관리 (12/20)

- 코드: 원지 = P + 지종 + 평량 (PMNL350), 원단 = S + 지종(지종배합) + 골유형 (SK01EF)
- 규격 칸: 견적 줄, 소요량, 발주 줄, 재고 Lot (+ Lot 제조사). 예전 품목의 장·폭으로 채운다
- 완제품·구성품의 재단 규격(item.sheet_length/width) = 기준 원지(원단만이면 원단)의 장·폭
- 합지 원단 규격(liner_length/width): 품목·합판 구성·견적 줄·디자인 의뢰. 원지와 다를 수 있어
  예전 원단 품목의 장·폭으로 채우고, 원단 품목에 규격이 없던 합판은 시트 규격으로 채운다
- 규격만 다른 원지·원단 품목은 하나로 합친다. 참조는 모두 남긴 품목으로 옮기고, 합쳐진 품목은
  예전 코드 그대로 사용 중지로 남긴다 (이력·사양 차수가 예전 품목을 가리킨다)
- 원지·원단의 자재 구매 단가는 규격을 붙여 표준 단가로 옮긴다
- 합판 시트 규격은 바꾸지 않는다. 예전 품목 규격과 합판 시트가 달랐던 진행 중 Job은 자재 Lot
  규격이 합판과 달라 자동 차감되지 않으므로 확인이 필요하다

되돌리기는 칸만 지운다. 합친 품목과 코드는 되돌리지 않는다 (필요하면 백업으로).

Revision ID: a7c9e1f3b5d2
Revises: f6a8c0e2d4b7
Create Date: 2026-12-20 12:00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a7c9e1f3b5d2"
down_revision: Union[str, Sequence[str], None] = "f6a8c0e2d4b7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 규격 칸을 두는 표: 품목 칸
SIZED = {
    "stock_lot": "t.item_id",
    "purchase_order_line": "t.item_id",
    "mrp_requirement": "t.item_id",
    "quote_line": "COALESCE(t.sheet_item_id, t.liner_item_id)",
}
# 합지 원단 규격을 두는 표: (칸 앞말, 예전 원단 품목 칸)
LINER = {
    "item": ("", "t.base_liner_item_id"),
    "layout": ("", "t.liner_item_id"),
    "quote_line": ("", "t.liner_item_id"),
    "design_request_item": (
        "req_",
        "(SELECT f.base_liner_item_id FROM item f WHERE f.id = t.item_id)",
    ),
}
LINER_PAIR = "(liner_length IS NULL) = (liner_width IS NULL)"
PAIR = "(sheet_length IS NULL) = (sheet_width IS NULL)"
NEW_CODE = (
    "CASE category WHEN 'P' THEN 'P' || paper_type || lpad(gsm::text, 3, '0') "
    "ELSE 'S' || mix || flute END"
)
COMPLETE = (
    "((category = 'P' AND paper_type IS NOT NULL AND gsm IS NOT NULL) OR "
    "(category = 'S' AND mix IS NOT NULL AND flute IS NOT NULL))"
)


def upgrade() -> None:
    op.add_column("stock_lot", sa.Column("maker", sa.Text(), nullable=True))
    for table, item in SIZED.items():
        op.add_column(table, sa.Column("sheet_length", sa.Integer(), nullable=True))
        op.add_column(table, sa.Column("sheet_width", sa.Integer(), nullable=True))
        op.execute(
            f"UPDATE {table} t SET sheet_length = i.sheet_length, sheet_width = i.sheet_width "
            f"FROM item i WHERE i.id = {item} AND i.category IN ('P', 'S') "
            "AND i.sheet_length IS NOT NULL AND i.sheet_width IS NOT NULL"
        )
        op.create_check_constraint("sheet_size", table, PAIR)
    for table, (pre, item) in LINER.items():
        op.add_column(table, sa.Column(f"{pre}liner_length", sa.Integer(), nullable=True))
        op.add_column(table, sa.Column(f"{pre}liner_width", sa.Integer(), nullable=True))
        op.execute(
            f"UPDATE {table} t SET {pre}liner_length = i.sheet_length, "
            f"{pre}liner_width = i.sheet_width FROM item i WHERE i.id = {item} "
            "AND i.sheet_length IS NOT NULL AND i.sheet_width IS NOT NULL"
        )
        if not pre:
            op.create_check_constraint("liner_size", table, LINER_PAIR)
    op.execute(
        "UPDATE layout SET liner_length = sheet_length, liner_width = sheet_width "
        "WHERE liner_item_id IS NOT NULL AND liner_length IS NULL"
    )
    op.execute(
        "UPDATE item t SET sheet_length = i.sheet_length, sheet_width = i.sheet_width FROM item i "
        "WHERE t.category IN ('F', 'I') AND i.id = t.base_sheet_item_id "
        "AND i.sheet_length IS NOT NULL AND i.sheet_width IS NOT NULL"
    )
    # 자재 구매 단가 → 표준 단가. 지종·평량(골)이 없는 품목의 단가는 맞출 곳이 없어 그대로 둔다
    movable = f"m.item_id = i.id AND {COMPLETE} AND m.price_unit IN ('SHT', 'REAM', 'M2', 'KG')"
    op.execute(
        "INSERT INTO sheet_price (partner_id, category, paper_type, gsm, mix, flute, sheet_length, "
        "sheet_width, price_unit, unit_price, valid_from, is_active, note, created_by, updated_by) "
        "SELECT m.partner_id, i.category, i.paper_type, i.gsm, i.mix, i.flute, i.sheet_length, "
        "i.sheet_width, m.price_unit, m.unit_price, m.valid_from, m.is_active, m.note, "
        f"m.created_by, m.updated_by FROM material_price m, item i WHERE {movable} ORDER BY m.id"
    )
    op.execute(f"DELETE FROM material_price m USING item i WHERE {movable}")

    # 규격만 다른 품목 합치기: 사용 중인 것 중 가장 먼저 만든 품목을 남긴다
    op.execute(
        "CREATE TEMP TABLE sheet_merge ON COMMIT DROP AS "
        f"SELECT id AS old_id, {NEW_CODE} AS code, first_value(id) OVER "
        f"(PARTITION BY {NEW_CODE} ORDER BY is_active DESC, id) AS new_id "
        f"FROM item WHERE {COMPLETE}"
    )
    conn = op.get_bind()
    refs = conn.execute(
        sa.text(
            "SELECT c.conrelid::regclass::text, quote_ident(a.attname) FROM pg_constraint c "
            "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1] "
            "WHERE c.contype = 'f' AND c.confrelid = 'item'::regclass"
        )
    ).all()
    for table, column in refs:
        op.execute(
            f"UPDATE {table} t SET {column} = s.new_id FROM sheet_merge s "
            f"WHERE t.{column} = s.old_id AND s.old_id <> s.new_id"
        )
    op.execute(
        "UPDATE item i SET is_active = false, "
        "note = concat_ws(' / ', i.note, '12/20 ' || s.code || '(으)로 합침') "
        "FROM sheet_merge s WHERE i.id = s.old_id AND s.old_id <> s.new_id"
    )
    op.execute(
        "UPDATE item i SET code = s.code, "
        # 품목명 끝의 규격(예: 마닐라 350g 788×1091)을 뺀다
        r"name = COALESCE(NULLIF(regexp_replace(i.name, '\s*\d{3,4}\s*[×xX*]\s*\d{3,4}\s*$', ''), "
        "''), i.name) FROM sheet_merge s WHERE i.id = s.new_id AND s.old_id = s.new_id"
    )
    op.execute(
        "UPDATE item SET sheet_length = NULL, sheet_width = NULL WHERE category IN ('P', 'S')"
    )
    op.execute("DELETE FROM number_format WHERE scope IN ('item.P', 'item.S')")  # 기본 형식으로


def downgrade() -> None:
    for table, (pre, _) in LINER.items():
        if not pre:
            op.drop_constraint("liner_size", table, type_="check")
        op.drop_column(table, f"{pre}liner_width")
        op.drop_column(table, f"{pre}liner_length")
    for table in SIZED:
        op.drop_constraint("sheet_size", table, type_="check")
        op.drop_column(table, "sheet_width")
        op.drop_column(table, "sheet_length")
    op.drop_column("stock_lot", "maker")
