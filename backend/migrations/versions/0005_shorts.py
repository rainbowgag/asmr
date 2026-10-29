"""shorts: job kind, source shorts template

Revision ID: 0005
Revises: 0004
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = '0005'
down_revision: Union[str, Sequence[str], None] = '0004'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('jobs', sa.Column('kind', sa.String(length=16), nullable=False, server_default='long'))
    op.create_index('ix_jobs_kind', 'jobs', ['kind'])
    op.add_column('live_sources', sa.Column('short_template_id', sa.Integer(),
                                            sa.ForeignKey('templates.id'), nullable=True))


def downgrade() -> None:
    op.drop_column('live_sources', 'short_template_id')
    op.drop_index('ix_jobs_kind', table_name='jobs')
    op.drop_column('jobs', 'kind')
