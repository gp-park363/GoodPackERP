"""메뉴별 조회 권한·역할 권한 다시 보기 (12/16, 부서별 대메뉴)

Revision ID: d5a2c8e4f1b6
Revises: b3e1f7a9c2d4
Create Date: 2026-12-16 17:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd5a2c8e4f1b6'
down_revision: Union[str, Sequence[str], None] = 'b3e1f7a9c2d4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# (역할, 권한) 더하기 / 빼기
ADD = [
    # 디자인 조회: 영업 조회가 있던 역할은 그대로 보게 (디자인부는 아래에서 영업 조회를 뺀다)
    *(
        (r, "design.view")
        for r in ("sales", "design", "design_die", "design_output", "planning", "purchasing",
                  "management", "finance", "shipping")
    ),
    # 생산현장 조회: Job 조회가 있던 역할 중 디자인부 빼고
    *((r, "production.floor.view") for r in ("sales", "planning", "floor", "purchasing", "management")),
    # 외주 발주 작성은 생산관리로 (외주 발주 메뉴가 생산관리)
    ("planning", "outsource.edit"),
    # 재무 메뉴: 매입·외주 정산 조회, 월 마감 조회 (원가 조회는 Job 원가·손익만)
    *((r, "costing.settle.view") for r in ("finance", "purchasing", "management")),
    *((r, "costing.close.view") for r in ("finance", "management")),
    # 재무가 정산을 맞춰 볼 때 발주·외주 발주 조회
    ("finance", "purchase.view"),
    ("finance", "outsource.view"),
    # 기준정보 관리자가 단가 화면(공정 단가표·자재 단가·원지 표준 단가)을 열 수 있게
    ("masterdata_admin", "data.price"),
]
REMOVE = [
    # 디자인부: 영업 메뉴 대신 디자인 메뉴 (견적·수주 상세는 링크로 볼 수 있다)
    ("design", "sales.view"),
    ("design_die", "sales.view"),
    ("design_output", "sales.view"),
    # 출력실은 준비 작업이 없어 Job 조회도 뺀다 (디자인실·목형실은 Job 화면에서 준비 작업)
    ("design_output", "production.job.view"),
    ("purchasing", "outsource.edit"),
]


def _add(pairs) -> None:
    for role, permission in pairs:
        op.execute(
            sa.text(
                "INSERT INTO role_permission (role_code, permission) "
                "SELECT :r, :p WHERE :r IN (SELECT code FROM role) ON CONFLICT DO NOTHING"
            ).bindparams(r=role, p=permission)
        )


def _remove(pairs) -> None:
    for role, permission in pairs:
        op.execute(
            sa.text(
                "DELETE FROM role_permission WHERE role_code = :r AND permission = :p"
            ).bindparams(r=role, p=permission)
        )


def upgrade() -> None:
    _add(ADD)
    _remove(REMOVE)


def downgrade() -> None:
    _add(REMOVE)
    _remove(ADD)
