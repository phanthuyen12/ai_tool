"""widen_topic_fields_to_5000_chars

Revision ID: d3e5f7a9b2c4
Revises: a7d2c4e9b1f0
Create Date: 2026-12-03 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'd3e5f7a9b2c4'
down_revision: Union[str, Sequence[str], None] = 'a7d2c4e9b1f0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column('projects', 'topic', type_=sa.String(length=5000), existing_type=sa.String(length=1000))
    op.alter_column(
        'batch_items', 'topic_variant', type_=sa.String(length=5000), existing_type=sa.String(length=1000)
    )


def downgrade() -> None:
    op.alter_column('projects', 'topic', type_=sa.String(length=1000), existing_type=sa.String(length=5000))
    op.alter_column(
        'batch_items', 'topic_variant', type_=sa.String(length=1000), existing_type=sa.String(length=5000)
    )
