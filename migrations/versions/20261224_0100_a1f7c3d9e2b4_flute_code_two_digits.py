"""골유형 코드 2자리 (12/23): 1자리 골유형(B·E·A·F·G)은 뒤에 0을 채운다 (B → B0)

원단 코드 형식 S{mix:3}{flute:2}로 되돌리면서, 그 사이 1자리 골유형으로 만든 값을 맞춘다.
- code_value(flute): B → B0 (B0가 이미 있으면 B만 지운다)
- item.flute·sheet_price.flute: B → B0
- 원단 품목 코드: SS18B → SS18B0 (품목 사이 연결은 id라 코드만 바꾼다)
1자리 골유형이 없으면 바뀌는 것이 없다.

Revision ID: a1f7c3d9e2b4
Revises: f8eaaa105221
Create Date: 2026-12-24 01:00:00

"""

from typing import Sequence, Union

from alembic import op


revision: str = "a1f7c3d9e2b4"
down_revision: Union[str, Sequence[str], None] = "f8eaaa105221"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        INSERT INTO code_value (type, code, name, sort_order, is_active, note,
                                created_at, updated_at, created_by, updated_by)
        SELECT type, code || '0', name, sort_order, is_active, note,
               created_at, now(), created_by, updated_by
        FROM code_value
        WHERE type = 'flute' AND length(code) = 1
        ON CONFLICT (type, code) DO NOTHING
        """
    )
    op.execute(
        """
        UPDATE item SET code = 'S' || mix || flute || '0', flute = flute || '0'
        WHERE category = 'S' AND length(flute) = 1 AND code = 'S' || mix || flute
        """
    )
    op.execute("UPDATE item SET flute = flute || '0' WHERE length(flute) = 1")
    op.execute("UPDATE sheet_price SET flute = flute || '0' WHERE length(flute) = 1")
    op.execute("DELETE FROM code_value WHERE type = 'flute' AND length(code) = 1")


def downgrade() -> None:
    # 1자리였던 값을 따로 남기지 않아 되돌리지 않는다 (B0로 처음 넣은 값과 구분할 수 없음)
    pass
