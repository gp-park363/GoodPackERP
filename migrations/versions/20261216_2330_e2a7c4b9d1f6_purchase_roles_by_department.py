"""자재구매 부서별 권한 (12/16): 부자재·부속품 = 구매, 원지·원단 입고 = 생산관리, 발주 = 영업

Revision ID: e2a7c4b9d1f6
Revises: d8e3f1a5b7c9
Create Date: 2026-12-16 23:30:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e2a7c4b9d1f6'
down_revision: Union[str, Sequence[str], None] = 'd8e3f1a5b7c9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 역할 → (더할 권한, 뺄 권한)
CHANGES = {
    # 구매/외주: 부자재·부속품만 (원지·원단 발주서는 보지도 고치지도 않는다)
    "purchasing": (
        ("purchase.sub.view", "purchase.sub.order", "purchase.sub.receive"),
        ("purchase.view", "purchase.order.edit", "purchase.receive"),
    ),
    # 생산관리: 원지·원단 입고 (전체 조회·회신 대리 입력은 그대로)
    "planning": (("purchase.sheet.view", "purchase.sheet.receive"), ()),
    # 영업: 원지·원단 발주 (purchase.sheet.order는 이미 있음) + 자재구매 원지·원단 화면 조회
    "sales": (("purchase.sheet.view",), ()),
}


def _exec(sql: str, **kw) -> None:
    op.execute(sa.text(sql).bindparams(**kw))


def upgrade() -> None:
    for role, (add, remove) in CHANGES.items():
        for p in add:
            _exec(
                "INSERT INTO role_permission (role_code, permission) "
                "SELECT :r, :p WHERE :r IN (SELECT code FROM role) ON CONFLICT DO NOTHING",
                r=role,
                p=p,
            )
        for p in remove:
            _exec("DELETE FROM role_permission WHERE role_code = :r AND permission = :p", r=role, p=p)
    op.execute("UPDATE role SET name = '구매/외주 (부자재·부속품)' WHERE code = 'purchasing' AND name = '구매/외주'")


def downgrade() -> None:
    op.execute("UPDATE role SET name = '구매/외주' WHERE code = 'purchasing' AND name = '구매/외주 (부자재·부속품)'")
    for role, (add, remove) in CHANGES.items():
        for p in add:
            _exec("DELETE FROM role_permission WHERE role_code = :r AND permission = :p", r=role, p=p)
        for p in remove:
            _exec(
                "INSERT INTO role_permission (role_code, permission) "
                "SELECT :r, :p WHERE :r IN (SELECT code FROM role) ON CONFLICT DO NOTHING",
                r=role,
                p=p,
            )
