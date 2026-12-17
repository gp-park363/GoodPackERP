"""설비 ID 8자리 통일 (12/17): 예전 코드(P01 …)를 구분 + 일련 6 (PR000001 …)으로

설비 ID가 형식에 맞지 않는 설비만 바꾼다 (등록 순서대로, 구분별 다음 일련). 다른 표는 설비를
id로 잇기 때문에 코드만 바뀐다. 예전 코드는 관리번호가 비어 있으면 관리번호로, 있으면 비고에
남긴다 (예전 번호로도 찾게).

Revision ID: e4a9c1f7b3d2
Revises: d8f2b6c4e1a9
Create Date: 2026-12-18 09:00:00

"""
import re
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'e4a9c1f7b3d2'
down_revision: Union[str, Sequence[str], None] = 'd8f2b6c4e1a9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ID = re.compile(r"^([A-Z]{2})(\d{6})$")


def upgrade() -> None:
    conn = op.get_bind()
    rows = conn.execute(
        sa.text("SELECT id, kind, code, mgmt_no, note, is_active FROM equipment ORDER BY id")
    ).all()
    last: dict[str, int] = {
        k: v
        for k, v in conn.execute(
            sa.text("SELECT key, last_value FROM number_sequence WHERE scope = 'equipment'")
        )
    }
    for r in rows:  # 이미 형식에 맞는 ID의 일련
        m = ID.match(r.code)
        if m and m.group(1) == r.kind:
            last[r.kind] = max(last.get(r.kind, 0), int(m.group(2)))
    for r in rows:
        m = ID.match(r.code)
        if m and m.group(1) == r.kind:
            continue
        seq = last.get(r.kind, 0) + 1
        last[r.kind] = seq
        code = f"{r.kind}{seq:06d}"
        taken = r.mgmt_no is None and conn.scalar(
            sa.text(
                "SELECT 1 FROM equipment WHERE kind = :k AND mgmt_no = :m AND is_active "
                "AND id <> :id"
            ),
            {"k": r.kind, "m": r.code, "id": r.id},
        )
        if r.mgmt_no is None and not taken:
            mgmt, note = r.code, r.note
        else:
            mgmt = r.mgmt_no
            note = "; ".join(x for x in (r.note, f"예전 설비 ID {r.code}") if x)
        conn.execute(
            sa.text("UPDATE equipment SET code = :c, mgmt_no = :m, note = :n WHERE id = :id"),
            {"c": code, "m": mgmt, "n": note, "id": r.id},
        )
    for kind, value in last.items():
        conn.execute(
            sa.text(
                "INSERT INTO number_sequence (scope, key, last_value) "
                "VALUES ('equipment', :k, :v) ON CONFLICT (scope, key) "
                "DO UPDATE SET last_value = GREATEST(number_sequence.last_value, :v)"
            ),
            {"k": kind, "v": value},
        )


def downgrade() -> None:
    pass  # 바뀐 ID는 그대로 둔다 (예전 코드는 관리번호·비고에 남아 있음)
