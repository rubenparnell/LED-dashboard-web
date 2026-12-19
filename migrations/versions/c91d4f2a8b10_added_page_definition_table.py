"""added page_definition table

Revision ID: c91d4f2a8b10
Revises: a8e2df50c232
Create Date: 2026-12-19 21:40:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'c91d4f2a8b10'
down_revision = 'a8e2df50c232'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'page_definition',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('slug', sa.String(length=64), nullable=False),
        sa.Column('label', sa.String(length=64), nullable=False),
        sa.Column('sizes', sa.JSON(), nullable=False),
        sa.Column('refresh_seconds', sa.Integer(), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('data_source', sa.JSON(), nullable=True),
        sa.Column('layout', sa.JSON(), nullable=False),
        sa.Column('enabled', sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('slug'),
    )


def downgrade():
    op.drop_table('page_definition')
