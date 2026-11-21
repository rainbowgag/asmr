"""local library: several library videos merged into one new library video

Revision ID: 0009
Revises: 0008
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = '0009'
down_revision: Union[str, Sequence[str], None] = '0008'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'library_merges',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('item_ids', postgresql.JSONB(), nullable=False, server_default='[]'),
        sa.Column('names', postgresql.JSONB(), nullable=False, server_default='[]'),
        sa.Column('title', sa.String(length=255), nullable=False, server_default=''),
        sa.Column('status', sa.String(length=16), nullable=False, server_default='queued'),
        sa.Column('progress', sa.Float(), nullable=False, server_default='0'),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column('session_id', sa.Integer(), sa.ForeignKey('recording_sessions.id', ondelete='SET NULL'), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_library_merges_status', 'library_merges', ['status'])


def downgrade() -> None:
    op.drop_index('ix_library_merges_status', table_name='library_merges')
    op.drop_table('library_merges')
