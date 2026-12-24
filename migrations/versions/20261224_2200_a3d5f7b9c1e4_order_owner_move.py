"""수주에 딸린 발주는 영업, 입고는 생산관리 (12/24 결정 1·2)

- 외주: 생산 확정 때 초안 → 영업이 발주 (outsource.order). 생산관리는 사급 출고·대리 입력·외주 변경
- 구매 부속품(A): 영업이 발주·조정·정산 (purchase.acc.order), 생산관리가 입고 (purchase.acc.receive).
  부자재(R)는 그대로 관리 (purchase.sub.*)
- 목형: 발주는 목형실 그대로, 입고는 생산관리 (production.die.receive)
- 박·수지판: 영업만 발주·입고 (디자인에서 뺀다)
- 운영 설정 「생산 조정 영업 승인」은 코드 기본값(켬)이라 데이터는 없다

Revision ID: a3d5f7b9c1e4
Revises: f1c3a5e7b9d2
Create Date: 2026-12-24 22:00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a3d5f7b9c1e4"
down_revision: Union[str, Sequence[str], None] = "f1c3a5e7b9d2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ADD = {
    "sales": ("outsource.order", "outsource.view", "purchase.acc.view", "purchase.acc.order"),
    "planning": ("purchase.acc.view", "purchase.acc.receive", "production.die.receive"),
    "view_sales": ("purchase.acc.view",),
    "view_production": ("purchase.acc.view",),
}
REMOVE = {"design": ("production.plate.foil", "production.plate.resin")}
# 역할 설명: (지금, 바뀐 뒤)
DESC = {
    "sales": (
        "견적·수주·디자인 의뢰, 완제품·원지·원단 품목·공정, 원지·원단·박·수지판 발주, 외주 정산, "
        "자기 수주 생산 확정",
        "견적·수주·디자인 의뢰, 완제품·원지·원단 품목·공정, 원지·원단·박·수지판·외주·구매 부속품 "
        "발주, 매입·외주 정산, 자기 수주 생산 확정",
    ),
    "design": (
        "디자인 의뢰 접수·작업·검토, 인쇄 사양 확정, 합판 구성, 박·수지판 발주",
        "디자인 의뢰 접수·작업·검토, 인쇄 사양 확정, 합판 구성",
    ),
    "design_die": (
        "칼사이즈 확정, 합판 구성, 목형 단가·발주·입고",
        "칼사이즈 확정, 합판 구성, 목형 단가·발주·대장",
    ),
    "planning": (
        "Job·작업계획, 공정 조정 요청, 외주 발주, 원지·원단 입고·회신 대리 입력, 창고",
        "Job·작업계획, 공정 조정·외주 변경, 사급 출고, 원지·원단·목형·구매 부속품 입고, "
        "회신 대리 입력, 창고",
    ),
    "management": (
        "부자재·부속품 구매(발주·입고·재고·품목·단가), 협력사, 설비 관리",
        "부자재 구매(발주·입고·재고·품목·단가), 협력사, 설비 관리",
    ),
}


def _exec(sql: str, **kw: str) -> None:
    op.execute(sa.text(sql).bindparams(**kw))


def _grant(role: str, perm: str) -> None:
    _exec(
        "INSERT INTO role_permission (role_code, permission) "
        "SELECT code, :p FROM role WHERE code = :r ON CONFLICT DO NOTHING",
        r=role,
        p=perm,
    )


def _revoke(role: str, perm: str) -> None:
    _exec("DELETE FROM role_permission WHERE role_code = :r AND permission = :p", r=role, p=perm)


def upgrade() -> None:
    for role, perms in ADD.items():
        for p in perms:
            _grant(role, p)
    for role, perms in REMOVE.items():
        for p in perms:
            _revoke(role, p)
    for role, (_old, new) in DESC.items():
        _exec("UPDATE role SET description = :d WHERE code = :r", r=role, d=new)


def downgrade() -> None:
    for role, (old, _new) in DESC.items():
        _exec("UPDATE role SET description = :d WHERE code = :r", r=role, d=old)
    for role, perms in REMOVE.items():
        for p in perms:
            _grant(role, p)
    for role, perms in ADD.items():
        for p in perms:
            _revoke(role, p)
