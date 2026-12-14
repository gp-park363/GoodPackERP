"""합판 구성 유형을 단독·혼재 둘로 (12/14). 단독 = 제품 하나(구성품 포함), 혼재 = 제품 여럿.

다면취(multi)는 제품 하나 → 단독. 세트(set)는 박스 + 그 구성품이라 제품 하나 → 단독.
이종 혼재(mixed)는 혼재 그대로.

Revision ID: b7e2c4d1f0a9
Revises: a13a7ca9fbab
Create Date: 2026-12-14 19:00:00
"""

from alembic import op

revision = "b7e2c4d1f0a9"
down_revision = "a13a7ca9fbab"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint(op.f("ck_layout_layout_type"), "layout", type_="check")
    op.execute("UPDATE layout SET layout_type = 'single' WHERE layout_type IN ('multi', 'set')")
    op.create_check_constraint(
        op.f("ck_layout_layout_type"), "layout", "layout_type IN ('single','mixed')"
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_layout_layout_type"), "layout", type_="check")
    op.create_check_constraint(
        op.f("ck_layout_layout_type"), "layout", "layout_type IN ('single','multi','mixed','set')"
    )
