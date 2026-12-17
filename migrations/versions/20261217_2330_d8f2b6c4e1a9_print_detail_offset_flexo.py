"""인쇄 세부 공정 (12/17): 오프셋 OFFSET · 플렉소 FLEXO

품목의 인쇄 방식에서 자동으로 정한다 (소부의 CTP·PS와 같게). 외주처 선택·단가가 방식별로
나뉜다. 지금 있는 데이터:
- 사내 인쇄 단가(세부 공정 없음) → 오프셋 (사내 인쇄기). 외주 단가는 공통으로 둔다.
- 품목 라우팅·Job 확정 라우팅·작업지시의 인쇄 줄 → 품목의 인쇄 방식

Revision ID: d8f2b6c4e1a9
Revises: c5e1a7d3b9f2
Create Date: 2026-12-17 23:30:00

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'd8f2b6c4e1a9'
down_revision: Union[str, Sequence[str], None] = 'c5e1a7d3b9f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DETAIL = (
    "(SELECT d.id FROM process_detail d WHERE d.process_code = 'OP01' AND d.code = "
    "CASE {pm} WHEN 'offset' THEN 'OFFSET' WHEN 'flexo' THEN 'FLEXO' END)"
)
# Job의 인쇄 방식 = 첫 품목 (같은 Job 품목은 탈지까지 공정이 같다)
JOB_PM = (
    "(SELECT i.print_method FROM job_item ji JOIN item i ON i.id = ji.item_id "
    "WHERE ji.job_id = {t}.job_id ORDER BY ji.id LIMIT 1)"
)


def upgrade() -> None:
    op.execute(
        "INSERT INTO process_detail (process_code, code, name, sort_order, is_active) VALUES "
        "('OP01', 'OFFSET', '오프셋', 10, true), ('OP01', 'FLEXO', '플렉소', 20, true) "
        "ON CONFLICT (process_code, code) DO NOTHING"
    )
    offset = "(SELECT id FROM process_detail WHERE process_code = 'OP01' AND code = 'OFFSET')"
    op.execute(
        f"""
        UPDATE process_rate r SET process_detail_id = {offset}
         WHERE r.process_code = 'OP01' AND r.process_detail_id IS NULL AND r.partner_id IS NULL
           AND NOT EXISTS (
               SELECT 1 FROM process_rate c
                WHERE c.process_code = 'OP01' AND c.process_detail_id = {offset}
                  AND c.partner_id IS NULL
                  AND c.equipment_id IS NOT DISTINCT FROM r.equipment_id
                  AND c.valid_from IS NOT DISTINCT FROM r.valid_from
           )
        """
    )
    item_pm = "(SELECT i.print_method FROM item i WHERE i.id = routing_line.item_id)"
    op.execute(
        f"UPDATE routing_line SET process_detail_id = {DETAIL.format(pm=item_pm)} "
        "WHERE process_code = 'OP01' AND process_detail_id IS NULL"
    )
    for table in ("job_routing", "work_order"):
        pm = JOB_PM.format(t=table)
        op.execute(
            f"UPDATE {table} SET process_detail_id = {DETAIL.format(pm=pm)} "
            "WHERE process_code = 'OP01' AND process_detail_id IS NULL"
        )


def downgrade() -> None:
    ids = "(SELECT id FROM process_detail WHERE process_code = 'OP01')"
    for table in ("job_routing", "work_order", "routing_line", "process_rate", "process_material"):
        op.execute(f"UPDATE {table} SET process_detail_id = NULL WHERE process_detail_id IN {ids}")
    op.execute("DELETE FROM process_detail WHERE process_code = 'OP01'")
