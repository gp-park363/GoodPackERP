"""소부 → 출력, 세부 공정 CTP·PS → 대국전·하드롱, 발주서 줄·Job에 CTP 표시 (12/31, 가이드 2단계)

- process OP00 이름 「출력」, 세부 공정 CTP → DG 대국전, PS → HL 하드롱. 인쇄에 UV 세부 공정.
- 판 종류 칸(plate_type)·필름 출력 시각·설정 「판 종류 기본값」을 없애고 CTP 칸(기본 켬)을 넣는다.
- 판형은 사람이 고르지 않는다: 판 공정·견적 공정 줄의 출력은 세부 공정을 비우고,
  Job 라우팅·작업지시는 판의 칼사이즈로 판형을 넣는다.
- 옛 줄의 뜻(CTP·PS)이 없어졌으므로 사내 판 단가는 정한 값(9,000 / 20,000, 출력비 0)으로 바꾸고
  판재 연결은 사용 안 함으로 둔다 (지우지 않음).

Revision ID: c4e6a8b0d2f5
Revises: b3d5f7a9c1e4
Create Date: 2026-12-31 14:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4e6a8b0d2f5"
down_revision: str | Sequence[str] | None = "b3d5f7a9c1e4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PLATE_TABLES = ("quote_option", "quote_line", "sales_order_line")
CTP_TABLES = ("sales_order_line", "job")
DETAIL = "(SELECT id FROM process_detail WHERE process_code = 'OP00' AND code = '{}')"
NAMES = (("CTP", "DG", "대국전"), ("PS", "HL", "하드롱"))
OLD_NAMES = (("DG", "CTP", "CTP판"), ("HL", "PS", "PS판 (필름 출력)"))

# 판형 (calc/plate.py와 같은 규칙): 무거운 골 합지 → 하드롱, 칼사이즈 → 시트 규격 순
PRESS = f"""
    CASE
      WHEN l.print_method = 'uv' THEN {DETAIL.format("DG")}
      WHEN rtrim(upper(coalesce(li.flute, '')), '0') IN ('A','EB','BB','BA')
        THEN {DETAIL.format("HL")}
      WHEN l.blank_length > 0 AND l.blank_width > 0 THEN
        CASE WHEN greatest(l.blank_length, l.blank_width) <= 1020
              AND least(l.blank_length, l.blank_width) <= 720
             THEN {DETAIL.format("DG")} ELSE {DETAIL.format("HL")} END
      WHEN l.sheet_length > 0 AND l.sheet_width > 0 THEN
        CASE WHEN greatest(l.sheet_length, l.sheet_width) <= 1040
              AND least(l.sheet_length, l.sheet_width) <= 740
             THEN {DETAIL.format("DG")} ELSE {DETAIL.format("HL")} END
      ELSE {DETAIL.format("DG")}
    END
"""


def _rename(names: tuple[tuple[str, str, str], ...], *, default: str | None) -> None:
    for old, new, name in names:
        op.execute(
            f"UPDATE process_detail SET code = '{new}', name = '{name}', "
            f"is_default = {str(new == default).lower()} "
            f"WHERE process_code = 'OP00' AND code = '{old}'"
        )


def upgrade() -> None:
    op.execute("UPDATE process SET name = '출력' WHERE code = 'OP00' AND name = '소부'")
    op.execute(
        "UPDATE process SET note = replace(replace(note, 'CTP 판재 소모', '판재 소모'), '소부', '출력') "
        "WHERE code = 'OP00'"
    )
    op.execute(
        "UPDATE code_value SET name = '출력기' WHERE type = 'equipment_kind' AND code = 'PL' "
        "AND name = '소부기 (CTP)'"
    )
    _rename(NAMES, default=None)
    op.execute(
        "INSERT INTO process_detail (process_code, code, name, sort_order, is_active) "
        "SELECT 'OP01', 'UV', 'UV', 15, true WHERE EXISTS "
        "(SELECT 1 FROM process WHERE code = 'OP01') "
        "ON CONFLICT (process_code, code) DO NOTHING"
    )
    for table in ("job_routing", "work_order"):
        op.execute(
            f"UPDATE {table} t SET process_detail_id = {PRESS} "
            "FROM job j JOIN layout l ON l.id = j.layout_id "
            "LEFT JOIN item li ON li.id = l.liner_item_id "
            "WHERE t.job_id = j.id AND t.process_code = 'OP00'"
        )
    for table in ("routing_line", "quote_option_process"):
        op.execute(f"UPDATE {table} SET process_detail_id = NULL WHERE process_code = 'OP00'")
    # 사내 판 단가 = 원료비 단가(판), 출력비 = 단위단가 0
    for code, price in (("DG", 9000), ("HL", 20000)):
        op.execute(
            f"UPDATE process_rate SET unit_price = 0, base_fee = 0, min_charge = 0, "
            f"material_price = {price}, material_basis = 'plate' "
            f"WHERE process_code = 'OP00' AND partner_id IS NULL "
            f"AND process_detail_id = {DETAIL.format(code)}"
        )
    op.execute("UPDATE process_material SET is_active = false WHERE process_code = 'OP00'")
    op.execute("DELETE FROM setting WHERE key = 'production.plate_type_default'")

    for table in CTP_TABLES:
        op.add_column(
            table, sa.Column("ctp", sa.Boolean(), server_default="true", nullable=False)
        )
    op.execute("UPDATE sales_order_line SET ctp = false WHERE plate_type = 'PS'")
    op.execute(
        "UPDATE job SET ctp = false WHERE EXISTS (SELECT 1 FROM job_item ji "
        "JOIN sales_order_line ln ON ln.id = ji.order_line_id "
        "WHERE ji.job_id = job.id AND NOT ln.ctp)"
    )
    for table in PLATE_TABLES:
        op.drop_constraint(op.f(f"ck_{table}_plate_type"), table, type_="check")
        op.drop_column(table, "plate_type")
    op.drop_column("work_order", "film_done_at")
    op.add_column("work_order", sa.Column("remake_plates", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("work_order", "remake_plates")
    op.add_column(
        "work_order", sa.Column("film_done_at", sa.DateTime(timezone=True), nullable=True)
    )
    for table in PLATE_TABLES:
        op.add_column(
            table, sa.Column("plate_type", sa.Text(), server_default="CTP", nullable=False)
        )
        op.create_check_constraint(
            op.f(f"ck_{table}_plate_type"), table, "plate_type IN ('CTP','PS')"
        )
    op.execute("UPDATE sales_order_line SET plate_type = 'PS' WHERE NOT ctp")
    for table in CTP_TABLES:
        op.drop_column(table, "ctp")
    op.execute("UPDATE process_material SET is_active = true WHERE process_code = 'OP00'")
    uv = "(SELECT id FROM process_detail WHERE process_code = 'OP01' AND code = 'UV')"
    for table in (
        "job_routing", "work_order", "routing_line", "quote_option_process",
        "process_rate", "process_material",
    ):  # fmt: skip
        op.execute(f"UPDATE {table} SET process_detail_id = NULL WHERE process_detail_id = {uv}")
    op.execute("DELETE FROM process_detail WHERE process_code = 'OP01' AND code = 'UV'")
    _rename(OLD_NAMES, default="CTP")
    op.execute("UPDATE process SET name = '소부' WHERE code = 'OP00' AND name = '출력'")
    op.execute(
        "UPDATE code_value SET name = '소부기 (CTP)' WHERE type = 'equipment_kind' "
        "AND code = 'PL' AND name = '출력기'"
    )
