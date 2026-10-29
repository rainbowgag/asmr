"""source soft delete, audio asset duration

Revision ID: 0004
Revises: 0003
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = '0004'
down_revision: Union[str, Sequence[str], None] = '0003'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('live_sources', sa.Column('deleted_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('assets', sa.Column('duration_ms', sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column('assets', 'duration_ms')
    op.drop_column('live_sources', 'deleted_at')
