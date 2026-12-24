"""디자인·목형 의뢰 분리 (12/24 결정): 의뢰 → 접수 → 작업 → 확정

- design_request.kind: design 디자인 의뢰(디자인부, 대상 제품) / die 목형 의뢰(목형실, 대상 판)
- 상태: 작성 → 의뢰(submitted) → 접수 → 작업(working) → 확정(confirmed), 보완 요청, 중지.
  예전 「완료」(done, 접수 때 닫힘)는 디자인 작업이 끝났으면 확정, 아니면 작업
- 의뢰 대상: design_request_item.item_id(제품) 또는 layout_id(판), 목형 구분 die_need
- 판 구성 요청값(독판·합판·조·시트)은 없앤다: 판은 영업이 견적·판 대장에서 정한다
- 판이 연결된 디자인 의뢰는 같은 내용의 목형 의뢰(MR-)를 만들어 판·목형 작업을 옮긴다
- 목형 의뢰 접수·작업 권한 sales.request.die (목형실)

Revision ID: c8e2a4f6b1d3
Revises: a3d5f7b9c1e4
Create Date: 2026-12-25 10:00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c8e2a4f6b1d3"
down_revision: Union[str, Sequence[str], None] = "a3d5f7b9c1e4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TZ = sa.DateTime(timezone=True)
ACTIVE = "'draft','submitted','accepted','working','returned'"
OLD_ACTIVE = "'draft','submitted','accepted','returned'"
REQ_COLS = (
    "req_layout",
    "req_up",
    "req_sheet_item_id",
    "req_sheet_length",
    "req_sheet_width",
    "req_liner_length",
    "req_liner_width",
)
COPY = (
    "customer_id, quote_id, title, due_date, contact_name, submitted_at, accepted_at, "
    "started_at, confirmed_at, note, created_by, updated_by, created_at, updated_at, row_version"
)
PERM = ("design_die", "sales.request.die")


def upgrade() -> None:
    # ---------------------------------------------------------------- 의뢰 머리
    op.add_column(
        "design_request", sa.Column("kind", sa.Text(), server_default="design", nullable=False)
    )
    op.add_column("design_request", sa.Column("started_at", TZ, nullable=True))
    op.add_column("design_request", sa.Column("confirmed_at", TZ, nullable=True))
    op.create_check_constraint("kind", "design_request", "kind IN ('design','die')")
    op.drop_constraint(op.f("ck_design_request_status"), "design_request", type_="check")
    # 예전 완료: 디자인 작업이 남았으면 작업, 다 끝났으면(또는 작업 없이 완료) 확정
    op.execute(
        """
        UPDATE design_request r SET status = 'working', started_at = r.accepted_at
        WHERE r.status = 'done' AND EXISTS (
            SELECT 1 FROM design d JOIN design_request_item ri ON ri.id = d.request_item_id
            WHERE ri.request_id = r.id AND d.status NOT IN ('fixed', 'stopped')
        )
        """
    )
    op.execute(
        "UPDATE design_request SET status = 'confirmed', confirmed_at = updated_at"
        " WHERE status = 'done'"
    )
    op.create_check_constraint(
        "status",
        "design_request",
        "status IN ('draft','submitted','accepted','working','confirmed','returned','stopped')",
    )
    op.drop_index("uq_design_request_quote_active", table_name="design_request")
    op.create_index(
        "uq_design_request_quote_active",
        "design_request",
        ["quote_id", "kind"],
        unique=True,
        postgresql_where=sa.text(f"quote_id IS NOT NULL AND status IN ({ACTIVE})"),
    )

    # ---------------------------------------------------------------- 의뢰 대상
    op.add_column("design_request_item", sa.Column("layout_id", sa.BigInteger(), nullable=True))
    op.add_column("design_request_item", sa.Column("die_need", sa.Text(), nullable=True))
    op.create_foreign_key(
        op.f("fk_design_request_item_layout_id_layout"),
        "design_request_item",
        "layout",
        ["layout_id"],
        ["id"],
    )
    op.create_index(
        op.f("ix_design_request_item_layout_id"), "design_request_item", ["layout_id"]
    )
    op.alter_column("design_request_item", "item_id", nullable=True)

    # ---------------------------------------------------------------- 판이 붙은 의뢰 → 목형 의뢰
    op.execute(
        f"""
        INSERT INTO design_request (code, kind, status, {COPY})
        SELECT 'MR' || substr(r.code, 3), 'die',
               CASE WHEN r.status = 'returned' THEN 'submitted' ELSE r.status END, {COPY}
        FROM design_request r
        WHERE r.kind = 'design' AND (
            EXISTS (SELECT 1 FROM layout l WHERE l.request_id = r.id)
            OR EXISTS (SELECT 1 FROM prep_task t WHERE t.request_id = r.id)
        )
        """
    )
    op.execute(
        """
        CREATE TEMP TABLE request_split ON COMMIT DROP AS
        SELECT d.id AS old_id, m.id AS new_id
        FROM design_request d JOIN design_request m ON m.code = 'MR' || substr(d.code, 3)
        WHERE d.kind = 'design' AND m.kind = 'die'
        """
    )
    op.execute(
        """
        INSERT INTO design_request_item (request_id, seq, layout_id, die_need, ack_rev)
        SELECT s.new_id, 10 * row_number() OVER (PARTITION BY s.new_id ORDER BY l.id), l.id,
               CASE WHEN EXISTS (
                   SELECT 1 FROM layout_tool t WHERE t.layout_id = l.id AND t.kind = 'MD'
               ) THEN 'reuse' ELSE 'new' END, 0
        FROM request_split s JOIN layout l ON l.request_id = s.old_id
        """
    )
    op.execute(
        "UPDATE layout l SET request_id = s.new_id FROM request_split s"
        " WHERE l.request_id = s.old_id"
    )
    op.execute(
        "UPDATE prep_task t SET request_id = s.new_id FROM request_split s"
        " WHERE t.request_id = s.old_id"
    )
    # 판이 모두 확정된 목형 의뢰는 확정 (판 구성·칼사이즈 확정)
    op.execute(
        f"""
        UPDATE design_request r SET status = 'confirmed', confirmed_at = now()
        WHERE r.kind = 'die' AND r.status IN ({ACTIVE}) AND r.status <> 'draft'
          AND NOT EXISTS (
            SELECT 1 FROM design_request_item ri JOIN layout l ON l.id = ri.layout_id
            WHERE ri.request_id = r.id AND l.status <> 'confirmed'
          )
          AND EXISTS (SELECT 1 FROM design_request_item ri WHERE ri.request_id = r.id)
        """
    )
    op.execute(
        """
        INSERT INTO number_sequence (scope, key, last_value)
        SELECT 'die_request', substr(code, 4, 8), max(substr(code, 13)::int)
        FROM design_request WHERE kind = 'die' AND code ~ '^MR-[0-9]{8}-[0-9]+$'
        GROUP BY substr(code, 4, 8)
        ON CONFLICT (scope, key)
        DO UPDATE SET last_value = greatest(number_sequence.last_value, excluded.last_value)
        """
    )

    # ---------------------------------------------------------------- 판 구성 요청값 없앰
    op.drop_constraint(op.f("ck_design_request_item_req_layout"), "design_request_item", type_="check")
    op.drop_constraint(
        op.f("fk_design_request_item_req_sheet_item_id_item"), "design_request_item", type_="foreignkey"
    )
    for name in REQ_COLS:
        op.drop_column("design_request_item", name)
    op.create_check_constraint(
        "target", "design_request_item", "(item_id IS NULL) <> (layout_id IS NULL)"
    )
    op.create_check_constraint(
        "die_need",
        "design_request_item",
        "die_need IS NULL OR die_need IN ('new','reuse','modify')",
    )
    op.create_unique_constraint(
        op.f("uq_design_request_item_layout_id"), "design_request_item", ["layout_id", "request_id"]
    )

    # ---------------------------------------------------------------- 권한
    op.execute(
        sa.text(
            "INSERT INTO role_permission (role_code, permission) SELECT :r, :p"
            " WHERE EXISTS (SELECT 1 FROM role WHERE code = :r) ON CONFLICT DO NOTHING"
        ).bindparams(r=PERM[0], p=PERM[1])
    )


def downgrade() -> None:
    op.execute(
        sa.text("DELETE FROM role_permission WHERE role_code = :r AND permission = :p").bindparams(
            r=PERM[0], p=PERM[1]
        )
    )
    op.drop_constraint(op.f("uq_design_request_item_layout_id"), "design_request_item", type_="unique")
    op.drop_constraint(op.f("ck_design_request_item_die_need"), "design_request_item", type_="check")
    op.drop_constraint(op.f("ck_design_request_item_target"), "design_request_item", type_="check")
    op.add_column(
        "design_request_item",
        sa.Column("req_layout", sa.Text(), server_default="single", nullable=False),
    )
    op.add_column("design_request_item", sa.Column("req_up", sa.Integer(), nullable=True))
    op.add_column(
        "design_request_item", sa.Column("req_sheet_item_id", sa.BigInteger(), nullable=True)
    )
    for name in ("req_sheet_length", "req_sheet_width", "req_liner_length", "req_liner_width"):
        op.add_column("design_request_item", sa.Column(name, sa.Integer(), nullable=True))
    op.create_foreign_key(
        op.f("fk_design_request_item_req_sheet_item_id_item"),
        "design_request_item",
        "item",
        ["req_sheet_item_id"],
        ["id"],
    )
    op.create_check_constraint(
        "req_layout", "design_request_item", "req_layout IN ('single','gang')"
    )
    # 목형 의뢰 → 같은 번호의 디자인 의뢰로 판·목형 작업을 되돌리고 지운다
    op.execute(
        """
        UPDATE layout l SET request_id = d.id
        FROM design_request m JOIN design_request d ON d.code = 'DR' || substr(m.code, 3)
        WHERE m.kind = 'die' AND l.request_id = m.id
        """
    )
    op.execute(
        """
        UPDATE prep_task t SET request_id = d.id
        FROM design_request m JOIN design_request d ON d.code = 'DR' || substr(m.code, 3)
        WHERE m.kind = 'die' AND t.request_id = m.id
        """
    )
    op.execute(
        "UPDATE layout SET request_id = NULL WHERE request_id IN"
        " (SELECT id FROM design_request WHERE kind = 'die')"
    )
    op.execute(
        "UPDATE prep_task SET request_id = NULL WHERE request_id IN"
        " (SELECT id FROM design_request WHERE kind = 'die')"
    )
    op.execute(
        "DELETE FROM design_request_item WHERE request_id IN"
        " (SELECT id FROM design_request WHERE kind = 'die')"
    )
    op.execute("DELETE FROM design_request WHERE kind = 'die'")
    op.execute("DELETE FROM design_request_item WHERE item_id IS NULL")
    op.alter_column("design_request_item", "item_id", nullable=False)
    op.drop_index(op.f("ix_design_request_item_layout_id"), table_name="design_request_item")
    op.drop_constraint(
        op.f("fk_design_request_item_layout_id_layout"), "design_request_item", type_="foreignkey"
    )
    op.drop_column("design_request_item", "die_need")
    op.drop_column("design_request_item", "layout_id")

    op.drop_index("uq_design_request_quote_active", table_name="design_request")
    op.drop_constraint(op.f("ck_design_request_status"), "design_request", type_="check")
    op.execute(
        "UPDATE design_request SET status = 'done' WHERE status IN ('working', 'confirmed')"
    )
    op.create_check_constraint(
        "status",
        "design_request",
        "status IN ('draft','submitted','accepted','returned','done','stopped')",
    )
    op.create_index(
        "uq_design_request_quote_active",
        "design_request",
        ["quote_id"],
        unique=True,
        postgresql_where=sa.text(f"quote_id IS NOT NULL AND status IN ({OLD_ACTIVE})"),
    )
    op.drop_constraint(op.f("ck_design_request_kind"), "design_request", type_="check")
    op.drop_column("design_request", "confirmed_at")
    op.drop_column("design_request", "started_at")
    op.drop_column("design_request", "kind")
