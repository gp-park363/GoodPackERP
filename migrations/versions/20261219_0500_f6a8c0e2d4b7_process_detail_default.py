"""세부 공정 「기본」 (12/18): 세부 공정을 비운 줄은 그 공정의 기본 세부 공정으로 본다

접착(OP07) 세부 공정 단면접착 M1 · 삼면접착 M3 를 넣고(이미 있으면 그대로)
기본 = 소부 CTP판 · 인쇄 오프셋 · 접착 단면접착.
품목 라우팅의 세부 공정 빈 접착 줄 → 단면접착. Job·작업지시는 그대로 두고 단가 조회에서 기본으로 본다.

Revision ID: f6a8c0e2d4b7
Revises: e5f7b9d1c3a6
Create Date: 2026-12-19 05:00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "f6a8c0e2d4b7"
down_revision: Union[str, Sequence[str], None] = "e5f7b9d1c3a6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

M1 = "(SELECT id FROM process_detail WHERE process_code = 'OP07' AND code = 'M1')"


def upgrade() -> None:
    op.add_column(
        "process_detail",
        sa.Column("is_default", sa.Boolean(), server_default="false", nullable=False),
    )
    op.execute(
        "INSERT INTO process_detail (process_code, code, name, sort_order, is_active) "
        "SELECT 'OP07', v.code, v.name, v.sort_order, true "
        "FROM (VALUES ('M1', '단면접착', 10), ('M3', '삼면접착', 20)) AS v(code, name, sort_order) "
        "WHERE EXISTS (SELECT 1 FROM process WHERE code = 'OP07') "
        "ON CONFLICT (process_code, code) DO NOTHING"
    )
    # 기본: 소부 CTP판 · 인쇄 오프셋 · 접착 단면접착 (12/18 화면에서 정한 값)
    op.execute(
        "UPDATE process_detail SET is_default = true WHERE (process_code, code) IN "
        "(('OP00', 'CTP'), ('OP01', 'OFFSET'), ('OP07', 'M1'))"
    )
    op.execute(
        f"UPDATE routing_line SET process_detail_id = {M1} "
        "WHERE process_code = 'OP07' AND process_detail_id IS NULL"
    )


def downgrade() -> None:
    op.drop_column("process_detail", "is_default")
