"""역할 조정 (12/18 2차) + 협력사 역할 두 가지

- 원지·원단 공급사 회신 대리 입력 = 생산관리 (영업에서 뺀다)
- 외주 정산(마감) = 영업 (생산관리에서 뺀다)
- 재무조회 = 단가·원가 열도 본다
- 생산 확정 수동 실행 = 영업은 자기 수주만(sales.order.release.own), 영업리더는 전체.
  생산관리의 전체 실행 권한은 뺀다
- 원지·원단 입고 = 생산관리만 (생산출하는 부자재·부속품 입고만)
- 협력사: 회신·실적·출고(partner_work) / 정산(partner_settlement) 두 가지.
  partner_reply·partner_result·partner_ship 사용자는 partner_work로 옮긴다

Revision ID: e5c1a7b3d9f2
Revises: d3b8f6a2c4e7
Create Date: 2026-12-18 21:00:00

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'e5c1a7b3d9f2'
down_revision: Union[str, Sequence[str], None] = 'd3b8f6a2c4e7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# role: (추가, 빼기)
CHANGES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "sales": (("costing.settle.outsource", "sales.order.release.own"), ("purchase.reply.proxy",)),
    "planning": ((), ("costing.settle.outsource", "sales.order.release")),
    "view_finance": (("data.price", "data.cost"), ()),
    "shipping": (("purchase.sub.receive", "purchase.sub.view"),
                 ("purchase.receive", "purchase.view")),
}
DESC = {
    "sales": "견적·수주·디자인 의뢰, 완제품·원지·원단 품목·공정, 원지·원단·박·수지판 발주, "
             "외주 정산, 자기 수주 생산 확정",
    "planning": "Job·작업계획, 공정 조정 요청, 외주 발주, 원지·원단 입고·회신 대리 입력, 창고",
    "shipping": "출하·적재·출하 확정, 재고 이동, 부자재·부속품 입고",
    "view_finance": "조회: 원가·손익·정산·월 마감 (단가·원가 열 포함)",
}
WORK = (
    "portal.po.view", "portal.po.reply", "portal.po.ship",
    "portal.os.view", "portal.os.reply", "portal.os.result", "portal.os.ship",
)
OLD_PORTAL = ("partner_reply", "partner_result", "partner_ship")


def _exec(sql: str, **kw) -> None:
    op.execute(sa.text(sql).bindparams(**kw))


def _grant(role: str, perms: tuple[str, ...]) -> None:
    for p in perms:
        _exec(
            "INSERT INTO role_permission (role_code, permission) VALUES (:c, :p) "
            "ON CONFLICT DO NOTHING",
            c=role, p=p,
        )


def upgrade() -> None:
    for role, (add, drop) in CHANGES.items():
        for p in drop:
            _exec("DELETE FROM role_permission WHERE role_code = :c AND permission = :p",
                  c=role, p=p)
        _grant(role, add)
    for role, d in DESC.items():
        _exec("UPDATE role SET description = :d WHERE code = :c", c=role, d=d)
    # 협력사 역할 두 가지
    _exec(
        "INSERT INTO role (code, name, scope, description, sort_order, is_active) "
        "VALUES ('partner_work', '회신·실적·출고', 'portal', "
        "'발주 회신·출하 통지, 외주 회신·실적·출고', 110, true) "
        "ON CONFLICT (code) DO NOTHING"
    )
    _exec("DELETE FROM role_permission WHERE role_code = 'partner_work'")
    _grant("partner_work", WORK)
    for old in OLD_PORTAL:
        _exec(
            "INSERT INTO user_role (user_id, role_code) "
            "SELECT user_id, 'partner_work' FROM user_role WHERE role_code = :c "
            "ON CONFLICT DO NOTHING",
            c=old,
        )
        _exec("DELETE FROM user_role WHERE role_code = :c", c=old)
        _exec("DELETE FROM role_permission WHERE role_code = :c", c=old)
        _exec("DELETE FROM role WHERE code = :c", c=old)
    _exec(
        "UPDATE role SET name = '정산', sort_order = 140, "
        "description = '확정된 매입·외주 정산서 조회' WHERE code = 'partner_settlement'"
    )
    _exec("DELETE FROM role_permission WHERE role_code = 'partner_settlement'")
    _grant("partner_settlement", ("portal.settlement",))


def downgrade() -> None:
    """권한만 되돌린다. 협력사 역할은 partner_work를 그대로 둔다 (옛 세 역할로 나눌 수 없다)."""
    for role, (add, drop) in CHANGES.items():
        for p in add:
            _exec("DELETE FROM role_permission WHERE role_code = :c AND permission = :p",
                  c=role, p=p)
        _grant(role, drop)
