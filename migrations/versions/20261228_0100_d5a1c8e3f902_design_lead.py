"""디자인리더 권한 (12/28): 담당자가 정해진 디자인 작업도 처리한다.

디자인 작업 화면의 사양 저장·파일·디자인비·작업 시작·새 버전·중지·컨펌 기록·디자인 확정·
진행 현황은 지정된 담당자와 디자인리더만 (담당자가 없으면 디자인 작업 권한자 누구나).

Revision ID: d5a1c8e3f902
Revises: c4e9a1f27b58
Create Date: 2026-12-28 01:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "d5a1c8e3f902"
down_revision: str | Sequence[str] | None = "c4e9a1f27b58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PERM = "sales.design.lead"


def upgrade() -> None:
    op.execute(
        "INSERT INTO role_permission (role_code, permission) "
        f"SELECT 'design_lead', '{PERM}' WHERE 'design_lead' IN (SELECT code FROM role) "
        "ON CONFLICT DO NOTHING"
    )


def downgrade() -> None:
    op.execute(f"DELETE FROM role_permission WHERE permission = '{PERM}'")
