"""단가 관리를 영업으로 (12/26): 부자재·설비를 뺀 모든 단가 = 영업 › 단가 관리

사내 공정 단가(새 권한 masterdata.rate.inhouse)·목형 단가·부속품 구매 단가(새 권한
masterdata.price.accessory)를 영업에. 목형실의 목형 단가 수정 권한, 생산관리의 사내 공정
단가(공정 수정 권한으로 하던 것)는 뺀다. 부자재 구매 단가는 관리 그대로.

a2e7에서 만들지 못한 process_note.layout_id 외래 키(use_alter)도 여기서 만든다.

Revision ID: b3f8d2c61e04
Revises: a2e7fb7f0341
Create Date: 2026-12-26 02:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "b3f8d2c61e04"
down_revision: str | Sequence[str] | None = "a2e7fb7f0341"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_PERMS = ("masterdata.rate.inhouse", "masterdata.price.accessory")
SALES_ADD = ("masterdata.rate.inhouse", "masterdata.tooling.die", "masterdata.price.accessory")

DESC = {
    "sales": (
        "견적·수주·디자인 의뢰, 완제품·원지·원단 품목·공정, 원지·원단·박·수지판·외주·구매 부속품 "
        "발주, 단가 관리(부자재 뺀 모든 단가), 매입·외주 정산, 자기 수주 생산 확정",
        "견적·수주·디자인 의뢰, 완제품·원지·원단 품목·공정, 원지·원단·박·수지판·외주·구매 부속품 "
        "발주, 매입·외주 정산, 자기 수주 생산 확정",
    ),
    "design_die": (
        "칼사이즈 확정, 합판 구성, 목형 발주·대장",
        "칼사이즈 확정, 합판 구성, 목형 단가·발주·대장",
    ),
}


def _q(v: str) -> str:
    return "'" + v.replace("'", "''") + "'"


def _arr(vals: Sequence[str]) -> str:
    return "ARRAY[" + ",".join(_q(v) for v in vals) + "]"


def upgrade() -> None:
    op.create_foreign_key(
        "fk_process_note_layout_id_layout", "process_note", "layout", ["layout_id"], ["id"]
    )
    op.execute(
        "INSERT INTO role_permission (role_code, permission) "
        f"SELECT 'sales', p FROM unnest({_arr(SALES_ADD)}) AS p "
        "WHERE 'sales' IN (SELECT code FROM role) ON CONFLICT DO NOTHING"
    )
    op.execute(
        "DELETE FROM role_permission "
        "WHERE role_code = 'design_die' AND permission = 'masterdata.tooling.die'"
    )
    for code, (new, _old) in DESC.items():
        op.execute(f"UPDATE role SET description = {_q(new)} WHERE code = {_q(code)}")


def downgrade() -> None:
    for code, (_new, old) in DESC.items():
        op.execute(f"UPDATE role SET description = {_q(old)} WHERE code = {_q(code)}")
    op.execute(
        "INSERT INTO role_permission (role_code, permission) "
        "SELECT 'design_die', 'masterdata.tooling.die' "
        "WHERE 'design_die' IN (SELECT code FROM role) ON CONFLICT DO NOTHING"
    )
    op.execute(
        "DELETE FROM role_permission WHERE role_code = 'sales' AND permission = "
        "'masterdata.tooling.die'"
    )
    op.execute(f"DELETE FROM role_permission WHERE permission = ANY({_arr(NEW_PERMS)})")
    op.drop_constraint("fk_process_note_layout_id_layout", "process_note", type_="foreignkey")
