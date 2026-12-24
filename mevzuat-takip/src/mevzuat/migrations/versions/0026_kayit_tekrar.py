"""başka kaynaktan gelen aynı düzenleme asıl kayda bağlanır (tekrar_id)

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-24
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0026'
down_revision: str | None = '0025'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table('kayitlar', schema=None) as batch_op:
        batch_op.add_column(sa.Column('tekrar_id', sa.Integer(), nullable=True))
        batch_op.create_index(batch_op.f('ix_kayitlar_tekrar_id'), ['tekrar_id'], unique=False)
        batch_op.create_foreign_key(batch_op.f('fk_kayitlar_tekrar_id_kayitlar'), 'kayitlar', ['tekrar_id'], ['id'])


def downgrade() -> None:
    with op.batch_alter_table('kayitlar', schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f('fk_kayitlar_tekrar_id_kayitlar'), type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_kayitlar_tekrar_id'))
        batch_op.drop_column('tekrar_id')
