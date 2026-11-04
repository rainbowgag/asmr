"""local library: per-video publish mode (whole video / Shorts only) and Shorts options

Revision ID: 0008
Revises: 0007
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = '0008'
down_revision: Union[str, Sequence[str], None] = '0007'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('recording_sessions', sa.Column('upload_mode', sa.String(length=16), nullable=False,
                                                  server_default='full'))
    op.add_column('recording_sessions', sa.Column('upload_shorts', postgresql.JSONB(), nullable=False,
                                                  server_default='{}'))


def downgrade() -> None:
    op.drop_column('recording_sessions', 'upload_shorts')
    op.drop_column('recording_sessions', 'upload_mode')
