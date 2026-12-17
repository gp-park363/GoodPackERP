"""금형 단가·외주 자동 발주 (12/17): 목형 = 목형실, 박·형압판·수지판 = 영업, 외주처 단가 = 영업

- tooling_rate: 금형 단가 (목형 / 박·형압판 / 수지판, 업체별 또는 공통)
- outsource_order.price_source: 단가 출처 (외주처 단가 / 일반 공정단가 / 없음 / 직접 입력)
- 권한: 영업 = 외주 단가·박·형압판·수지판 단가와 발주, 목형실 = 목형 단가.
  디자인실은 박·형압판·수지판 발주에서 빠진다.

Revision ID: a4c8e2f6b1d3
Revises: f3b8d2a6c1e4
Create Date: 2026-12-17 10:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a4c8e2f6b1d3'
down_revision: Union[str, Sequence[str], None] = 'f3b8d2a6c1e4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

CHANGES = {
    "sales": (
        ("masterdata.rate.outsource", "masterdata.tooling.plate", "production.plate.foil",
         "production.plate.resin"),
        (),
    ),
    "design_die": (("masterdata.tooling.die",), ()),
    "design": ((), ("production.plate.foil", "production.plate.resin")),
}


def _exec(sql: str, **kw) -> None:
    op.execute(sa.text(sql).bindparams(**kw))


def _grant(role: str, p: str) -> None:
    _exec(
        "INSERT INTO role_permission (role_code, permission) "
        "SELECT :r, :p WHERE :r IN (SELECT code FROM role) ON CONFLICT DO NOTHING",
        r=role,
        p=p,
    )


def _revoke(role: str, p: str) -> None:
    _exec("DELETE FROM role_permission WHERE role_code = :r AND permission = :p", r=role, p=p)


def upgrade() -> None:
    op.create_table(
        'tooling_rate',
        sa.Column('kind', sa.Text(), nullable=False),
        sa.Column('partner_id', sa.BigInteger(), nullable=True),
        sa.Column('basis', sa.Text(), nullable=False),
        sa.Column('unit_price', sa.Numeric(precision=14, scale=4), nullable=False),
        sa.Column('min_charge', sa.Numeric(precision=14, scale=0), nullable=False),
        sa.Column('lead_time_days', sa.Numeric(precision=6, scale=2), nullable=True),
        sa.Column('valid_from', sa.Date(), nullable=True),
        sa.Column('is_active', sa.Boolean(), nullable=False),
        sa.Column('note', sa.Text(), nullable=True),
        sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_by', sa.BigInteger(), nullable=True),
        sa.Column('updated_by', sa.BigInteger(), nullable=True),
        sa.CheckConstraint("basis IN ('fixed','area','area_color')", name=op.f('ck_tooling_rate_basis')),
        sa.CheckConstraint("kind IN ('die','foil','resin')", name=op.f('ck_tooling_rate_kind')),
        sa.ForeignKeyConstraint(['created_by'], ['app_user.id'], name=op.f('fk_tooling_rate_created_by_app_user')),
        sa.ForeignKeyConstraint(['partner_id'], ['partner.id'], name=op.f('fk_tooling_rate_partner_id_partner')),
        sa.ForeignKeyConstraint(['updated_by'], ['app_user.id'], name=op.f('fk_tooling_rate_updated_by_app_user')),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_tooling_rate')),
    )
    op.create_index(op.f('ix_tooling_rate_kind'), 'tooling_rate', ['kind'], unique=False)
    op.add_column('outsource_order', sa.Column('price_source', sa.Text(), nullable=True))
    for role, (add, remove) in CHANGES.items():
        for p in add:
            _grant(role, p)
        for p in remove:
            _revoke(role, p)


def downgrade() -> None:
    for role, (add, remove) in CHANGES.items():
        for p in add:
            _revoke(role, p)
        for p in remove:
            _grant(role, p)
    op.drop_column('outsource_order', 'price_source')
    op.drop_index(op.f('ix_tooling_rate_kind'), table_name='tooling_rate')
    op.drop_table('tooling_rate')
