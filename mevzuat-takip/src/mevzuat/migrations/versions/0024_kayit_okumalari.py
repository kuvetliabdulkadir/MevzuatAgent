"""rapora giren belgelerin arşivle aynı okunuşu

Revision ID: 0024
Revises: 0023
Create Date: 2026-11-29
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0024'
down_revision: str | None = '0023'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('kayit_okumalari',
    sa.Column('kayit_id', sa.Integer(), nullable=False),
    sa.Column('okundu', sa.DateTime(), nullable=False),
    sa.Column('okuyucu_surumu', sa.Integer(), nullable=False),
    sa.Column('okuma', sa.String(length=20), nullable=False),
    sa.Column('gorunum', sa.Text(), nullable=True),
    sa.Column('arama_metni', sa.Text(), nullable=True),
    sa.Column('sayfa_yolu', sa.String(length=500), nullable=True),
    sa.Column('pdf_yolu', sa.String(length=500), nullable=True),
    sa.Column('ekler', sa.JSON(), nullable=False),
    sa.Column('resimler', sa.JSON(), nullable=False),
    sa.Column('sayfalar', sa.JSON(), nullable=False),
    sa.Column('kusurlar', sa.JSON(), nullable=False),
    sa.ForeignKeyConstraint(['kayit_id'], ['kayitlar.id'], name=op.f('fk_kayit_okumalari_kayit_id_kayitlar')),
    sa.PrimaryKeyConstraint('kayit_id', name=op.f('pk_kayit_okumalari'))
    )


def downgrade() -> None:
    op.drop_table('kayit_okumalari')
