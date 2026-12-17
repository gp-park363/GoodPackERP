"""설비 ID·관리번호 (12/17): 목형과 같은 기준

- equipment.kind (설비 구분, 코드표 equipment_kind), mgmt_no (관리번호, 사용 중인 같은 구분끼리 유일)
- equipment_number_log: 바뀐 관리번호·설치 위치 이력
- 설비 ID = 구분 2 + 일련 6 (자동, 바뀌지 않음). 지금 설비 코드(P01 등)는 그대로 ID로 둔다.
- 설비 구분 기본안 (회사 확인 필요, 코드표에서 고친다). 지금 설비는 공정으로 구분을 정한다.

Revision ID: a6c3e8d2f5b9
Revises: e9b1f4c6a2d8
Create Date: 2026-12-17 21:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a6c3e8d2f5b9'
down_revision: Union[str, Sequence[str], None] = 'e9b1f4c6a2d8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

KINDS = [
    ("PL", "소부기 (CTP)", "OP00"),
    ("PR", "인쇄기", "OP01"),
    ("CT", "코팅기", "OP02"),
    ("PF", "후가공기", "OP03"),
    ("LM", "합지기", "OP04"),
    ("DC", "톰슨기", "OP05"),
    ("ST", "탈지기", "OP06"),
    ("GL", "접착기", "OP07"),
    ("PK", "포장기", "OP08"),
    ("ET", "기타", None),
]


def upgrade() -> None:
    op.add_column("equipment", sa.Column("kind", sa.Text(), server_default="ET", nullable=False))
    op.add_column("equipment", sa.Column("mgmt_no", sa.Text(), nullable=True))
    op.create_index(op.f("ix_equipment_mgmt_no"), "equipment", ["mgmt_no"])
    op.create_index(
        "uq_equipment_mgmt_no_in_use",
        "equipment",
        ["kind", "mgmt_no"],
        unique=True,
        postgresql_where=sa.text("is_active AND mgmt_no IS NOT NULL"),
    )
    op.create_table(
        "equipment_number_log",
        sa.Column("equipment_id", sa.BigInteger(), nullable=False),
        sa.Column("mgmt_no", sa.Text(), nullable=True),
        sa.Column("location_id", sa.BigInteger(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_by", sa.BigInteger(), nullable=True),
        sa.Column("updated_by", sa.BigInteger(), nullable=True),
        sa.ForeignKeyConstraint(["equipment_id"], ["equipment.id"], name=op.f("fk_equipment_number_log_equipment_id_equipment")),
        sa.ForeignKeyConstraint(["location_id"], ["location.id"], name=op.f("fk_equipment_number_log_location_id_location")),
        sa.ForeignKeyConstraint(["created_by"], ["app_user.id"], name=op.f("fk_equipment_number_log_created_by_app_user")),
        sa.ForeignKeyConstraint(["updated_by"], ["app_user.id"], name=op.f("fk_equipment_number_log_updated_by_app_user")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_equipment_number_log")),
    )
    op.create_index(op.f("ix_equipment_number_log_equipment_id"), "equipment_number_log", ["equipment_id"])
    op.create_index(op.f("ix_equipment_number_log_mgmt_no"), "equipment_number_log", ["mgmt_no"])
    for i, (code, name, _) in enumerate(KINDS, start=1):
        op.execute(
            sa.text(
                "INSERT INTO code_value (type, code, name, sort_order, is_active, note) "
                "VALUES ('equipment_kind', :c, :n, :o, true, '12/17 기본안 (회사 확인 필요)') "
                "ON CONFLICT DO NOTHING"
            ).bindparams(c=code, n=name, o=i * 10)
        )
    for code, _, process in KINDS:
        if process:
            op.execute(
                sa.text("UPDATE equipment SET kind = :c WHERE process_code = :p").bindparams(
                    c=code, p=process
                )
            )


def downgrade() -> None:
    op.execute("DELETE FROM code_value WHERE type = 'equipment_kind'")
    op.drop_table("equipment_number_log")
    op.drop_index("uq_equipment_mgmt_no_in_use", table_name="equipment")
    op.drop_index(op.f("ix_equipment_mgmt_no"), table_name="equipment")
    op.drop_column("equipment", "mgmt_no")
    op.drop_column("equipment", "kind")
