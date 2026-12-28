"""진행 기록·게시판 통합 (12/28): 「진행」 분류, 예전 메모(activity_log kind=note) → 게시판 글.

문서 화면은 게시판(사람이 쓰는 글, 바로 쓰기) · 기록(저절로 남는 상태 변경·컨펌) 탭으로 나뉜다.
메모는 쓴 사람·시각·파일을 그대로 「진행」 글로 옮기고 진행 기록에서는 지운다.

Revision ID: e6b2d9f4a013
Revises: d5a1c8e3f902
Create Date: 2026-12-28 02:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e6b2d9f4a013"
down_revision: str | Sequence[str] | None = "d5a1c8e3f902"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ENTITIES = (
    "quote",
    "design_request",
    "design",
    "sales_order",
    "job",
    "purchase_order",
    "outsource_order",
    "shipment",
)


def upgrade() -> None:
    op.drop_constraint("category", "board_post", type_="check")
    op.create_check_constraint(
        "category",
        "board_post",
        "category IN ('progress','change','question','share','etc')",
    )
    bind = op.get_bind()
    notes = bind.execute(
        sa.text(
            "SELECT id, entity, entity_id, content, file_id, created_by, created_at "
            "FROM activity_log WHERE kind = 'note' AND entity = ANY(:ents) ORDER BY id"
        ),
        {"ents": list(ENTITIES)},
    ).all()
    for n in notes:
        text = (n.content or "").strip()
        first = (text.splitlines() or [""])[0].strip()
        title = (first if len(first) <= 60 else first[:60] + "…") or "(첨부)"
        post_id = bind.execute(
            sa.text(
                "INSERT INTO board_post (category, title, body, entity, entity_id, depts, status, "
                "created_by, updated_by, created_at, updated_at) "
                "VALUES ('progress', :title, :body, :entity, :eid, '{}', 'info', "
                ":by, :by, :at, :at) RETURNING id"
            ),
            {
                "title": title,
                "body": text if text and text != title else None,
                "entity": n.entity,
                "eid": n.entity_id,
                "by": n.created_by,
                "at": n.created_at,
            },
        ).scalar_one()
        if n.file_id:
            bind.execute(
                sa.text(
                    "INSERT INTO board_file (post_id, file_id, created_by, updated_by, "
                    "created_at, updated_at) VALUES (:p, :f, :by, :by, :at, :at)"
                ),
                {"p": post_id, "f": n.file_id, "by": n.created_by, "at": n.created_at},
            )
        bind.execute(sa.text("DELETE FROM activity_log WHERE id = :id"), {"id": n.id})


def downgrade() -> None:
    # 옮긴 글은 게시판에 둔다 (되돌리면 분류 제약만 예전대로; 진행 글이 있으면 실패하므로 기타로)
    op.execute("UPDATE board_post SET category = 'etc' WHERE category = 'progress'")
    op.drop_constraint("category", "board_post", type_="check")
    op.create_check_constraint(
        "category", "board_post", "category IN ('change','question','share','etc')"
    )
