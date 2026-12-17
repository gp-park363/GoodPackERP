"""박·형압판·수지판 발주 역할 분리 (12/17): 영업에서 빼고 디자인부 담당자에게 주는 역할

- 새 역할 design_plate '디자인부 박·수지판 발주': 박·형압판(PP04)·수지판(PP05) 발주·입고,
  디자인 메뉴·Job·기준정보 조회. 디자인부 담당자에게 디자인실 역할과 함께 준다.
- 영업 역할에서 박·형압판·수지판 발주·입고를 뺀다. 박·수지판 단가 관리는 영업에 남긴다.

Revision ID: c2e7a9d4f8b1
Revises: a4c8e2f6b1d3
Create Date: 2026-12-17 14:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c2e7a9d4f8b1'
down_revision: Union[str, Sequence[str], None] = 'a4c8e2f6b1d3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ORDER = ("production.plate.foil", "production.plate.resin")
PLATE_ROLE = (
    "design.view",
    "masterdata.view",
    "production.job.view",
    *ORDER,
)


def _exec(sql: str, **kw) -> None:
    op.execute(sa.text(sql).bindparams(**kw))


def upgrade() -> None:
    _exec(
        "INSERT INTO role (code, name, scope, description, sort_order, is_active) VALUES "
        "('design_plate', '디자인부 박·수지판 발주', 'erp', :d, 26, true) "
        "ON CONFLICT (code) DO NOTHING",
        d="박·형압판·수지판 발주·입고 (생산 확정 Job의 준비 작업)",
    )
    for p in PLATE_ROLE:
        _exec(
            "INSERT INTO role_permission (role_code, permission) "
            "SELECT 'design_plate', :p WHERE 'design_plate' IN (SELECT code FROM role) "
            "ON CONFLICT DO NOTHING",
            p=p,
        )
    for p in ORDER:
        _exec("DELETE FROM role_permission WHERE role_code = 'sales' AND permission = :p", p=p)


def downgrade() -> None:
    for p in ORDER:
        _exec(
            "INSERT INTO role_permission (role_code, permission) "
            "SELECT 'sales', :p WHERE 'sales' IN (SELECT code FROM role) ON CONFLICT DO NOTHING",
            p=p,
        )
    op.execute("DELETE FROM user_role WHERE role_code = 'design_plate'")
    op.execute("DELETE FROM role_permission WHERE role_code = 'design_plate'")
    op.execute("DELETE FROM role WHERE code = 'design_plate'")
