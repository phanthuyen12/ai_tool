"""add_project_image_enhance_enabled

Revision ID: a7d2c4e9b1f0
Revises: 8f3c1a2b9d4e
Create Date: 2026-12-03 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a7d2c4e9b1f0'
down_revision: Union[str, Sequence[str], None] = 'c2d4e6f8a1b3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'projects',
        sa.Column('image_enhance_enabled', sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.alter_column('projects', 'image_enhance_enabled', server_default=None)


def downgrade() -> None:
    op.drop_column('projects', 'image_enhance_enabled')
