"""YouTube device-code authorisation: keep the (encrypted) device code with its one-time state

Revision ID: 0009
Revises: 0008
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = '0009'
down_revision: Union[str, Sequence[str], None] = '0008'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('oauth_states', sa.Column('payload_enc', sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column('oauth_states', 'payload_enc')
