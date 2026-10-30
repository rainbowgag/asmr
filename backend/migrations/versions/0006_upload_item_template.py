"""local library: a template chosen for one uploaded video; per-source speech removal switch

Revision ID: 0006
Revises: 0005
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = '0006'
down_revision: Union[str, Sequence[str], None] = '0005'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('recording_sessions', sa.Column('upload_template_id', sa.Integer(),
                                                  sa.ForeignKey('templates.id', ondelete='SET NULL'), nullable=True))
    op.add_column('live_sources', sa.Column('remove_speech', sa.Boolean(), nullable=False, server_default=sa.true()))


def downgrade() -> None:
    op.drop_column('live_sources', 'remove_speech')
    op.drop_column('recording_sessions', 'upload_template_id')
