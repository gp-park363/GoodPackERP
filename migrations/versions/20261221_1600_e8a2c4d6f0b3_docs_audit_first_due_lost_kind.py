"""문서·기록 조회 색인, 최초 확정 납기, 실주 사유 구분 (12/21 묶음 2)

- sales_order_line.first_due_date: 처음 확정한 납기. 납기를 바꿔도 남는다 (납기 준수율 기준)
  이미 납기를 확정한 라인은 채운다: 승인한 납기 변경이 있으면 바꾸기 전 납기, 없으면 지금 납기
- quote.lost_kind: 실주 사유 구분 (가격·납기·사양·기타). 지난 실주는 비워 둔다
- audit_log (entity, entity_id), file_download_log.downloaded_at 색인

Revision ID: e8a2c4d6f0b3
Revises: d7f1b3a5c9e2
Create Date: 2026-12-21 16:00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e8a2c4d6f0b3"
down_revision: Union[str, Sequence[str], None] = "d7f1b3a5c9e2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("sales_order_line", sa.Column("first_due_date", sa.Date(), nullable=True))
    op.execute(
        """
        UPDATE sales_order_line l
        SET first_due_date = COALESCE(
            (SELECT NULLIF(c.payload->>'old', '')::date
             FROM change_request c
             WHERE c.kind = 'due' AND c.status = 'approved'
               AND c.order_line_id = COALESCE(l.parent_line_id, l.id)
             ORDER BY c.decided_at, c.id LIMIT 1),
            l.due_date, o.due_date)
        FROM sales_order o, item i
        WHERE o.id = l.order_id AND i.id = l.item_id
          AND (l.due_confirmed_at IS NOT NULL OR l.released_at IS NOT NULL
               OR (o.status = 'confirmed' AND l.demand_kind = 'order'
                   AND i.category = 'F' AND i.procurement = 'buy'))
        """
    )
    op.add_column("quote", sa.Column("lost_kind", sa.Text(), nullable=True))
    op.create_check_constraint(
        op.f("ck_quote_lost_kind"),
        "quote",
        "lost_kind IS NULL OR lost_kind IN ('price','due','spec','etc')",
    )
    op.create_index("ix_audit_log_entity", "audit_log", ["entity", "entity_id"])
    op.create_index(
        op.f("ix_file_download_log_downloaded_at"), "file_download_log", ["downloaded_at"]
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_file_download_log_downloaded_at"), "file_download_log")
    op.drop_index("ix_audit_log_entity", "audit_log")
    op.drop_constraint(op.f("ck_quote_lost_kind"), "quote", type_="check")
    op.drop_column("quote", "lost_kind")
    op.drop_column("sales_order_line", "first_due_date")
