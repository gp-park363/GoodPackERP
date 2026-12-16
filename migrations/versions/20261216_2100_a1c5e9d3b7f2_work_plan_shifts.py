"""작업계획 (12/16): 인쇄 계획 보드 → 공정별 근무조(오늘 야간·내일 주간) 작업계획

- print_plan → work_plan, 근무조(shift) 칸, 기계는 선택 (공정 팀장이 정한다)
- 공정별 근무조 시각·시간 (비우면 운영 설정 기본값), 사용자 담당 공정
- 공정 팀장 역할 (기계 배정)

Revision ID: a1c5e9d3b7f2
Revises: 299a498f965f
Create Date: 2026-12-16 21:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a1c5e9d3b7f2'
down_revision: Union[str, Sequence[str], None] = '299a498f965f'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

RENAMES = [
    ("pk_print_plan", "pk_work_plan"),
    ("uq_print_plan_work_order_id", "uq_work_plan_work_order_id"),
    ("ck_print_plan_status", "ck_work_plan_status"),
    ("fk_print_plan_created_by_app_user", "fk_work_plan_created_by_app_user"),
    ("fk_print_plan_updated_by_app_user", "fk_work_plan_updated_by_app_user"),
    ("fk_print_plan_equipment_id_equipment", "fk_work_plan_equipment_id_equipment"),
    ("fk_print_plan_work_order_id_work_order", "fk_work_plan_work_order_id_work_order"),
]
INDEXES = [
    ("ix_print_plan_equipment_id", "ix_work_plan_equipment_id"),
    ("ix_print_plan_plan_date", "ix_work_plan_plan_date"),
]
LEAD = [
    "masterdata.view",
    "production.job.view",
    "production.floor.view",
    "production.equipment.assign",
    "mes.result.edit",
]


def _rename(table: str, pairs, indexes, seq_from: str, seq_to: str) -> None:
    for a, b in pairs:
        op.execute(f"ALTER TABLE {table} RENAME CONSTRAINT {a} TO {b}")
    for a, b in indexes:
        op.execute(f"ALTER INDEX {a} RENAME TO {b}")
    op.execute(f"ALTER SEQUENCE IF EXISTS {seq_from} RENAME TO {seq_to}")


def upgrade() -> None:
    op.rename_table("print_plan", "work_plan")
    _rename("work_plan", RENAMES, INDEXES, "print_plan_id_seq", "work_plan_id_seq")
    op.add_column(
        "work_plan", sa.Column("shift", sa.Text(), server_default="day", nullable=False)
    )
    op.create_check_constraint("ck_work_plan_shift", "work_plan", "shift IN ('night', 'day')")
    op.alter_column("work_plan", "equipment_id", nullable=True)
    op.alter_column("work_plan", "seq", server_default="0")
    op.add_column("process", sa.Column("day_start", sa.Text(), nullable=True))
    op.add_column("process", sa.Column("night_start", sa.Text(), nullable=True))
    op.add_column("process", sa.Column("shift_hours", sa.Integer(), nullable=True))
    op.add_column("app_user", sa.Column("process_codes", sa.Text(), nullable=True))
    # 예전 설정값은 쓰지 않는다 (확정 범위는 오늘 야간·내일 주간으로 고정, 시작 시각은 근무조)
    op.execute("DELETE FROM setting WHERE key IN ('plan.confirm_days', 'plan.day_start')")
    op.execute(
        "INSERT INTO role (code, name, scope, description, sort_order, is_active) VALUES "
        "('floor_lead', '공정 팀장', 'erp', '생산현장 공정별 팀장: 확정된 작업계획에 기계·순서 "
        "(담당 공정은 사용자 화면에서)', 45, true) ON CONFLICT (code) DO NOTHING"
    )
    for p in LEAD:
        op.execute(
            sa.text(
                "INSERT INTO role_permission (role_code, permission) SELECT 'floor_lead', :p "
                "WHERE 'floor_lead' IN (SELECT code FROM role) ON CONFLICT DO NOTHING"
            ).bindparams(p=p)
        )


def downgrade() -> None:
    op.execute("DELETE FROM user_role WHERE role_code = 'floor_lead'")
    op.execute("DELETE FROM role_permission WHERE role_code = 'floor_lead'")
    op.execute("DELETE FROM role WHERE code = 'floor_lead'")
    op.execute("DELETE FROM role_permission WHERE permission = 'production.equipment.assign'")
    op.drop_column("app_user", "process_codes")
    op.drop_column("process", "shift_hours")
    op.drop_column("process", "night_start")
    op.drop_column("process", "day_start")
    op.execute("DELETE FROM work_plan WHERE equipment_id IS NULL")
    op.alter_column("work_plan", "seq", server_default=None)
    op.alter_column("work_plan", "equipment_id", nullable=False)
    op.drop_constraint("ck_work_plan_shift", "work_plan", type_="check")
    op.drop_column("work_plan", "shift")
    _rename(
        "work_plan",
        [(b, a) for a, b in RENAMES],
        [(b, a) for a, b in INDEXES],
        "work_plan_id_seq",
        "print_plan_id_seq",
    )
    op.rename_table("work_plan", "print_plan")
