"""칼선·판배열 (12/29 흐름 개편 1단계, 12/29 회의): 판 → 판배열 → 칼선, 목형은 판배열에.

- 칼선(dieline_set): 견적 하나에 하나. 박스 줄(dieline_box) = 견적의 박스, 박스마다 칼선 도면.
- 판배열(dieline): 칼선 안에 여러 개. 앉힌 박스·조(dieline_line), 시트 규격, 칼사이즈 하나
  (기준 원지/원단), 합판 도면, 목형. 판의 구성·조·시트·칼사이즈·판배열 파일·잠금은 판배열의 사본.
- 지금 판마다 칼선 하나 + 판배열 하나를 만든다. 칼선 코드 = 판 코드의 L → K
  (견적 판처럼 임시 코드면 새 일련), 판배열 코드 = 칼선 코드-1.
- 칼선 의뢰 대상·목형 파일은 칼선에, 합판 도면·칼선 도면 파일과 목형 작업(PP03)은 판배열에 붙인다.

Revision ID: f3c7a9d2e1b4
Revises: e6b2d9f4a013
Create Date: 2026-12-29 01:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f3c7a9d2e1b4"
down_revision: str | Sequence[str] | None = "e6b2d9f4a013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TS = sa.DateTime(timezone=True)


def _audit() -> list[sa.Column]:
    return [
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("created_by", sa.BigInteger(), sa.ForeignKey("app_user.id"), nullable=True),
        sa.Column("updated_by", sa.BigInteger(), sa.ForeignKey("app_user.id"), nullable=True),
        sa.Column("created_at", TS, server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", TS, server_default=sa.text("now()"), nullable=False),
    ]


def _user(name: str) -> sa.Column:
    return sa.Column(name, sa.BigInteger(), sa.ForeignKey("app_user.id"), nullable=True)


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "dieline_set",
        sa.Column("code", sa.Text(), nullable=False, unique=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("customer_id", sa.BigInteger(), sa.ForeignKey("customer.id"), nullable=False),
        sa.Column("quote_id", sa.BigInteger(), nullable=True),
        sa.Column("serial", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("confirmed_at", TS, nullable=True),
        _user("confirmed_by"),
        sa.Column("request_id", sa.BigInteger(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        *_audit(),
        sa.CheckConstraint("status IN ('draft','confirmed','stopped')", name="status"),
    )
    op.create_index("ix_dieline_set_customer_id", "dieline_set", ["customer_id"])
    op.create_index("ix_dieline_set_quote_id", "dieline_set", ["quote_id"])
    op.create_foreign_key(
        "fk_dieline_set_quote_id_quote", "dieline_set", "quote", ["quote_id"], ["id"]
    )
    op.create_foreign_key(
        "fk_dieline_set_request_id_design_request",
        "dieline_set",
        "design_request",
        ["request_id"],
        ["id"],
    )
    op.create_table(
        "dieline_box",
        sa.Column("set_id", sa.BigInteger(), sa.ForeignKey("dieline_set.id"), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("item_id", sa.BigInteger(), sa.ForeignKey("item.id"), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        *_audit(),
        sa.UniqueConstraint("set_id", "item_id"),
    )
    op.create_index("ix_dieline_box_set_id", "dieline_box", ["set_id"])
    op.create_table(
        "dieline",
        sa.Column("set_id", sa.BigInteger(), sa.ForeignKey("dieline_set.id"), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("code", sa.Text(), nullable=False, unique=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("customer_id", sa.BigInteger(), sa.ForeignKey("customer.id"), nullable=False),
        sa.Column("material", sa.Text(), nullable=True),
        sa.Column("layout_type", sa.Text(), server_default="single", nullable=False),
        sa.Column("total_up", sa.Integer(), nullable=True),
        sa.Column("sheet_length", sa.Integer(), nullable=True),
        sa.Column("sheet_width", sa.Integer(), nullable=True),
        sa.Column("blank_length", sa.Numeric(precision=10, scale=2), nullable=True),
        sa.Column("blank_width", sa.Numeric(precision=10, scale=2), nullable=True),
        sa.Column("blank_confirmed_at", TS, nullable=True),
        _user("blank_confirmed_by"),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("confirmed_at", TS, nullable=True),
        _user("confirmed_by"),
        sa.Column("locked_at", TS, nullable=True),
        sa.Column("locked_reason", sa.Text(), nullable=True),
        sa.Column("file_id", sa.BigInteger(), sa.ForeignKey("file_object.id"), nullable=True),
        sa.Column("die_id", sa.BigInteger(), nullable=True),
        sa.Column("die_requested_at", TS, nullable=True),
        _user("die_requested_by"),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        *_audit(),
        sa.CheckConstraint("status IN ('draft','confirmed','stopped')", name="status"),
        sa.CheckConstraint("layout_type IN ('single','mixed')", name="layout_type"),
    )
    op.create_index("ix_dieline_set_id", "dieline", ["set_id"])
    op.create_index("ix_dieline_customer_id", "dieline", ["customer_id"])
    op.create_foreign_key("fk_dieline_die_id_asset", "dieline", "asset", ["die_id"], ["id"])
    op.create_table(
        "dieline_line",
        sa.Column("dieline_id", sa.BigInteger(), sa.ForeignKey("dieline.id"), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("item_id", sa.BigInteger(), sa.ForeignKey("item.id"), nullable=False),
        sa.Column("up", sa.Integer(), nullable=False),
        sa.Column("is_accessory", sa.Boolean(), server_default="false", nullable=False),
        *_audit(),
        sa.UniqueConstraint("dieline_id", "item_id"),
    )
    op.create_index("ix_dieline_line_dieline_id", "dieline_line", ["dieline_id"])

    for table, col, ref in (
        ("design_file", "dieline_set_id", "dieline_set"),
        ("design_file", "dieline_id", "dieline"),
        ("design_file", "dieline_box_id", "dieline_box"),
        ("design_request_item", "dieline_set_id", "dieline_set"),
        ("layout", "dieline_id", "dieline"),
        ("prep_task", "dieline_id", "dieline"),
    ):
        op.add_column(table, sa.Column(col, sa.BigInteger(), nullable=True))
        op.create_index(f"ix_{table}_{col}", table, [col])
        op.create_foreign_key(f"fk_{table}_{col}_{ref}", table, ref, [col], ["id"])
    op.create_unique_constraint(
        "uq_design_request_item_dieline_set_id",
        "design_request_item",
        ["dieline_set_id", "request_id"],
    )

    _backfill()
    op.drop_constraint("target", "design_request_item", type_="check")
    op.create_check_constraint(
        "target", "design_request_item", "(item_id IS NULL) <> (dieline_set_id IS NULL)"
    )
    op.drop_constraint("owner", "design_file", type_="check")
    op.create_check_constraint(
        "owner",
        "design_file",
        "(kind = 'customer' AND request_id IS NOT NULL)"
        " OR (kind IN ('die_customer','layout','cutline','die_etc')"
        " AND (layout_id IS NOT NULL OR dieline_set_id IS NOT NULL))"
        " OR (kind IN ('design','tooling','etc') AND design_id IS NOT NULL)",
    )


# 판에서 판배열로 옮기는 칸
STRUCT = (
    "sheet_length",
    "sheet_width",
    "blank_length",
    "blank_width",
    "blank_confirmed_at",
    "blank_confirmed_by",
    "file_id",
    "locked_at",
    "locked_reason",
    "layout_type",
    "total_up",
)


def _insert(bind: sa.Connection, table: str, values: dict) -> int:
    names = ", ".join(values)
    params = ", ".join(f":{k}" for k in values)
    return bind.execute(
        sa.text(f"INSERT INTO {table} ({names}) VALUES ({params}) RETURNING id"), values
    ).scalar_one()


def _backfill() -> None:
    bind = op.get_bind()
    cols = ", ".join(f"l.{c}" for c in STRUCT)
    lays = (
        bind.execute(
            sa.text(
                "SELECT l.id, l.code, l.name, l.customer_id, c.code AS cust, l.serial, "
                "l.layout_version, l.status, l.confirmed_at, l.confirmed_by, l.code_pending, "
                "l.is_active, l.request_id, l.quote_id, r.kind AS req_kind, "
                f"{cols} "
                "FROM layout l JOIN customer c ON c.id = l.customer_id "
                "LEFT JOIN design_request r ON r.id = l.request_id ORDER BY l.id"
            )
        )
        .mappings()
        .all()
    )
    top: dict[str, int] = {}  # 고객 코드 → 가장 큰 일련
    for lay in lays:
        if not lay["code_pending"] and lay["code"].startswith("L"):
            top[lay["cust"]] = max(top.get(lay["cust"], 0), lay["serial"] or 0)
    used: set[str] = set()
    for lay in lays:
        if not lay["code_pending"] and lay["code"].startswith("L"):
            code, serial, ver = "K" + lay["code"][1:], lay["serial"], lay["layout_version"]
        else:
            top[lay["cust"]] = top.get(lay["cust"], 0) + 1
            serial, ver = top[lay["cust"]], 1
            code = f"K{lay['cust']}{serial:04d}01"
        while code in used:  # 생길 일은 없지만 겹치면 새 일련
            top[lay["cust"]] = top.get(lay["cust"], 0) + 1
            serial, ver = top[lay["cust"]], 1
            code = f"K{lay['cust']}{serial:04d}01"
        used.add(code)
        set_id = _insert(
            bind,
            "dieline_set",
            {
                "code": code,
                "name": lay["name"],
                "customer_id": lay["customer_id"],
                "quote_id": lay["quote_id"],
                "serial": serial,
                "version": ver,
                "status": lay["status"],
                "confirmed_at": lay["confirmed_at"],
                "confirmed_by": lay["confirmed_by"],
                "request_id": lay["request_id"] if lay["req_kind"] == "die" else None,
                "is_active": lay["is_active"],
            },
        )
        lines = (
            bind.execute(
                sa.text(
                    "SELECT item_id, up, seq, is_accessory FROM layout_line "
                    "WHERE layout_id = :id ORDER BY seq, id"
                ),
                {"id": lay["id"]},
            )
            .mappings()
            .all()
        )
        for i, ln in enumerate(lines):
            _insert(
                bind,
                "dieline_box",
                {"set_id": set_id, "seq": (i + 1) * 10, "item_id": ln["item_id"]},
            )
        die_id = bind.execute(
            sa.text(
                "SELECT asset_id FROM layout_tool WHERE layout_id = :id AND kind = 'MD' LIMIT 1"
            ),
            {"id": lay["id"]},
        ).scalar()
        dl_id = _insert(
            bind,
            "dieline",
            {k: lay[k] for k in STRUCT}
            | {
                "set_id": set_id,
                "seq": 1,
                "code": f"{code}-1",
                "name": lay["name"],
                "customer_id": lay["customer_id"],
                "status": lay["status"],
                "confirmed_at": lay["confirmed_at"],
                "confirmed_by": lay["confirmed_by"],
                "die_id": die_id,
                "is_active": lay["is_active"],
            },
        )
        for ln in lines:
            _insert(bind, "dieline_line", dict(ln) | {"dieline_id": dl_id})
        bind.execute(
            sa.text("UPDATE layout SET dieline_id = :dl WHERE id = :id"),
            {"dl": dl_id, "id": lay["id"]},
        )
    for cust, last in top.items():
        bind.execute(
            sa.text(
                "INSERT INTO number_sequence (scope, key, last_value) VALUES ('dieline', :k, :v) "
                "ON CONFLICT (scope, key) DO UPDATE SET last_value = "
                "GREATEST(number_sequence.last_value, EXCLUDED.last_value)"
            ),
            {"k": f"K{cust}", "v": last},
        )
    bind.execute(
        sa.text(
            "UPDATE design_request_item ri SET dieline_set_id = d.set_id FROM layout l "
            "JOIN dieline d ON d.id = l.dieline_id WHERE l.id = ri.layout_id"
        )
    )
    bind.execute(
        sa.text(
            "UPDATE design_file f SET dieline_set_id = d.set_id, dieline_id = CASE WHEN "
            "f.kind IN ('layout','cutline') THEN d.id END FROM layout l "
            "JOIN dieline d ON d.id = l.dieline_id "
            "WHERE l.id = f.layout_id AND f.kind IN ('die_customer','layout','cutline','die_etc')"
        )
    )
    bind.execute(
        sa.text(
            "UPDATE prep_task t SET dieline_id = l.dieline_id FROM layout l "
            "WHERE t.task_code = 'PP03' AND l.id = t.layout_id"
        )
    )
    bind.execute(
        sa.text(
            "UPDATE prep_task t SET dieline_id = l.dieline_id FROM job j JOIN layout l "
            "ON l.id = j.layout_id WHERE t.task_code = 'PP03' AND t.dieline_id IS NULL "
            "AND j.id = t.job_id"
        )
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint("owner", "design_file", type_="check")
    op.create_check_constraint(
        "owner",
        "design_file",
        "(kind = 'customer' AND request_id IS NOT NULL)"
        " OR (kind IN ('die_customer','layout','cutline','die_etc') AND layout_id IS NOT NULL)"
        " OR (kind IN ('design','tooling','etc') AND design_id IS NOT NULL)",
    )
    op.execute("DELETE FROM design_request_item WHERE item_id IS NULL AND layout_id IS NULL")
    op.execute(
        "DELETE FROM design_file WHERE layout_id IS NULL "
        "AND kind IN ('die_customer','layout','cutline','die_etc')"
    )
    op.drop_constraint("target", "design_request_item", type_="check")
    op.create_check_constraint(
        "target", "design_request_item", "(item_id IS NULL) <> (layout_id IS NULL)"
    )
    op.execute("DELETE FROM number_sequence WHERE scope = 'dieline'")
    op.drop_constraint(
        "uq_design_request_item_dieline_set_id", "design_request_item", type_="unique"
    )
    for table, col, ref in (
        ("prep_task", "dieline_id", "dieline"),
        ("layout", "dieline_id", "dieline"),
        ("design_request_item", "dieline_set_id", "dieline_set"),
        ("design_file", "dieline_box_id", "dieline_box"),
        ("design_file", "dieline_id", "dieline"),
        ("design_file", "dieline_set_id", "dieline_set"),
    ):
        op.drop_constraint(f"fk_{table}_{col}_{ref}", table, type_="foreignkey")
        op.drop_index(f"ix_{table}_{col}", table_name=table)
        op.drop_column(table, col)
    op.drop_table("dieline_line")
    op.drop_table("dieline")
    op.drop_table("dieline_box")
    op.drop_table("dieline_set")
