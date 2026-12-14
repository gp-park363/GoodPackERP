"""완제품 기본 공정 (12/15): 원지만·원단만 = 소부·인쇄·(코팅·후가공)·톰슨·탈지·접착,
원지+원단 = 합지 포함, 싸바리 = 접착 대신 싸바리 (탈지 뒤). 포장은 끝에 그대로.

Revision ID: d5a1f3c9e7b2
Revises: c4d8e2a7b1f3
Create Date: 2026-12-15 09:00:00
"""

from alembic import op

revision = "d5a1f3c9e7b2"
down_revision = "c4d8e2a7b1f3"
branch_labels = None
depends_on = None

NEW = {
    "paper": "OP00>OP01>OP02>OP03>OP05>OP06>OP07>OP08",
    "board": "OP00>OP01>OP02>OP03>OP05>OP06>OP07>OP08",
    "paper_board": "OP00>OP01>OP02>OP03>OP04>OP05>OP06>OP07>OP08",
    "paper+sabari": "OP00>OP01>OP02>OP03>OP05>OP06>OP09>OP08",
    "paper_board+sabari": "OP00>OP01>OP02>OP03>OP04>OP05>OP06>OP09>OP08",
}
OLD = {
    "paper": "OP00>OP01>OP02>OP03>OP05>OP06>OP07>OP08",
    "board": "OP01>OP05>OP06>OP07>OP08",
    "paper_board": "OP00>OP01>OP02>OP03>OP04>OP05>OP06>OP07>OP08",
    "paper+sabari": "OP00>OP01>OP02>OP03>OP05>OP09>OP08",
    "paper_board+sabari": "OP00>OP01>OP02>OP03>OP04>OP05>OP09>OP08",
}


def _apply(steps: dict[str, str]) -> None:
    for key, value in steps.items():
        op.execute(
            f"UPDATE routing_template SET steps = '{value}' WHERE production_type = '{key}'"
        )


def upgrade() -> None:
    _apply(NEW)


def downgrade() -> None:
    _apply(OLD)
