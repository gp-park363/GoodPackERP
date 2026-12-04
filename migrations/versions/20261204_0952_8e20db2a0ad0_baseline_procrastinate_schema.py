"""baseline procrastinate schema

Revision ID: 8e20db2a0ad0
Revises: 
Create Date: 2026-12-04 09:52:58.791009

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '8e20db2a0ad0'
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """작업 큐(procrastinate) 스키마를 설치한다. 버전 업그레이드 시 별도 마이그레이션을 추가한다."""
    from app.worker import app as worker_app

    op.execute(worker_app.schema_manager.get_schema())


def downgrade() -> None:
    raise RuntimeError("baseline은 되돌리지 않는다. DB를 초기화하려면 docker compose down -v")
