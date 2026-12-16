"""자재구매 원지·원단 / 부자재·부속품 권한 분리 (12/16): 구분 조회·입고 권한, 구분 구매 역할

Revision ID: d8e3f1a5b7c9
Revises: c7d2e8f4a1b3
Create Date: 2026-12-16 23:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd8e3f1a5b7c9'
down_revision: Union[str, Sequence[str], None] = 'c7d2e8f4a1b3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 전체 권한(purchase.view·order.edit·receive)을 가진 구매/외주는 그대로 두 구분 모두.
# 구분만 맡는 담당자용 역할 두 개
ROLES = {
    "purchase_sheet": (
        "원지·원단 구매",
        "원지·원단 발주·회신·입고만 (부자재·부속품은 못 봄)",
        52,
        (
            "masterdata.view",
            "purchase.sheet.view",
            "purchase.sheet.order",
            "purchase.sheet.receive",
            "purchase.reply.proxy",
        ),
    ),
    "purchase_sub": (
        "부자재·부속품 구매",
        "부자재·부속품 발주·회신·입고·재고 (일정 없이 입고 포함, 원지·원단은 못 봄)",
        54,
        (
            "masterdata.view",
            "purchase.sub.view",
            "purchase.sub.order",
            "purchase.sub.receive",
            "purchase.reply.proxy",
        ),
    ),
}


def upgrade() -> None:
    for code, (name, desc, sort, perms) in ROLES.items():
        op.execute(
            sa.text(
                "INSERT INTO role (code, name, scope, description, sort_order, is_active) "
                "VALUES (:c, :n, 'erp', :d, :s, true) ON CONFLICT (code) DO NOTHING"
            ).bindparams(c=code, n=name, d=desc, s=sort)
        )
        for p in perms:
            op.execute(
                sa.text(
                    "INSERT INTO role_permission (role_code, permission) "
                    "SELECT :c, :p WHERE :c IN (SELECT code FROM role) ON CONFLICT DO NOTHING"
                ).bindparams(c=code, p=p)
            )


def downgrade() -> None:
    for code in ROLES:
        for table, col in (("user_role", "role_code"), ("role_permission", "role_code"), ("role", "code")):
            op.execute(sa.text(f"DELETE FROM {table} WHERE {col} = :c").bindparams(c=code))
