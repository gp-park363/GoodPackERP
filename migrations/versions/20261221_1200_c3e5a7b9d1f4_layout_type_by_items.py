"""판 구성 유형을 앉힌 품목 수로 (12/21 용어 정리)

- 합판 구성 → 판 구성. 유형: 독판(single) = 품목 한 가지, 합판(mixed) = 서로 다른 품목 둘 이상
- 박스 + 패딩처럼 제품 하나와 구성품을 같이 앉힌 것은 단독이었는데 합판으로 바꾼다
- 진행 중인 디자인 의뢰의 판 구성 요청값도 견적 줄의 판 구성에 맞춘다

되돌리기는 기본값만 지운다. 예전 유형(단독)은 되살리지 않는다.

Revision ID: c3e5a7b9d1f4
Revises: a7c9e1f3b5d2
Create Date: 2026-12-21 12:00:00

"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c3e5a7b9d1f4"
down_revision: Union[str, Sequence[str], None] = "a7c9e1f3b5d2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column("layout", "layout_type", server_default="single")
    op.execute(
        """
        UPDATE layout l
           SET layout_type = t.kind
          FROM (SELECT l2.id,
                       CASE WHEN count(ll.id) > 1 THEN 'mixed' ELSE 'single' END AS kind
                  FROM layout l2 LEFT JOIN layout_line ll ON ll.layout_id = l2.id
                 GROUP BY l2.id) t
         WHERE t.id = l.id AND l.layout_type <> t.kind
        """
    )
    op.execute(
        """
        UPDATE design_request_item ri
           SET req_layout = 'gang'
          FROM quote_line ql, layout l, design_request r
         WHERE ql.id = ri.quote_line_id AND l.id = ql.layout_id AND r.id = ri.request_id
           AND l.layout_type = 'mixed' AND ri.req_layout = 'single' AND ri.req_up IS NOT NULL
           AND r.status IN ('draft', 'submitted', 'accepted', 'returned')
        """
    )


def downgrade() -> None:
    op.alter_column("layout", "layout_type", server_default=None)
