"""add meeting_link to bookings

Revision ID: a1b2c3d4e5f6
Revises: c18e7e15e707
Create Date: 2026-12-01 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
import app.models._base


revision = 'a1b2c3d4e5f6'
down_revision = 'c18e7e15e707'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('bookings', sa.Column('meeting_link', sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column('bookings', 'meeting_link')
