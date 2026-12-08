"""add an audit trail for administrator book switches

Revision ID: d7f4a1c9b2e6
Revises: c4e7a9b1d2f3
Create Date: 2026-12-08
"""
from alembic import op
import sqlalchemy as sa


revision = 'd7f4a1c9b2e6'
down_revision = 'c4e7a9b1d2f3'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'book_switch_audits',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('purchase_id', sa.Integer(), sa.ForeignKey('purchases.id', ondelete='CASCADE'), nullable=False),
        sa.Column('admin_user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('old_book_id', sa.Integer(), sa.ForeignKey('books.id', ondelete='SET NULL'), nullable=True),
        sa.Column('new_book_id', sa.Integer(), sa.ForeignKey('books.id', ondelete='SET NULL'), nullable=True),
        sa.Column('switched_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_book_switch_audits_purchase_id', 'book_switch_audits', ['purchase_id'])


def downgrade():
    op.drop_index('ix_book_switch_audits_purchase_id', table_name='book_switch_audits')
    op.drop_table('book_switch_audits')
