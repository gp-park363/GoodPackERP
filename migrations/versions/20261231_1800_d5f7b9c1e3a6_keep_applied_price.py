"""발주·실적에 적용 단가를 남긴다 (12/31, 가이드 4단계)

- outsource_order.price_terms: 발주할 때의 단가표 줄. 정산이 이 단가를 쓴다.
- work_result.price_terms: 실적을 넣을 때의 사내 단가, press: 출력한 판형 (판형별 사용 개수).
- 지난 출력 실적의 판형은 작업지시의 세부 공정에서 채운다. 지난 단가는 알 수 없어 비워 둔다
  (비면 예전처럼 지금 단가표로 계산한다).

Revision ID: d5f7b9c1e3a6
Revises: c4e6a8b0d2f5
Create Date: 2026-12-31 18:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

# revision identifiers, used by Alembic.
revision: str = "d5f7b9c1e3a6"
down_revision: str | Sequence[str] | None = "c4e6a8b0d2f5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("outsource_order", sa.Column("price_terms", JSONB()))
    op.add_column("work_result", sa.Column("price_terms", JSONB()))
    op.add_column("work_result", sa.Column("press", sa.Text()))
    op.create_check_constraint("press", "work_result", "press IS NULL OR press IN ('dg','hl')")
    op.execute(
        """
        UPDATE work_result r SET press = lower(d.code)
        FROM work_order w JOIN process_detail d ON d.id = w.process_detail_id
        WHERE w.id = r.work_order_id AND w.process_code = 'OP00' AND d.code IN ('DG', 'HL')
        """
    )


def downgrade() -> None:
    op.drop_constraint("press", "work_result", type_="check")
    op.drop_column("work_result", "press")
    op.drop_column("work_result", "price_terms")
    op.drop_column("outsource_order", "price_terms")
