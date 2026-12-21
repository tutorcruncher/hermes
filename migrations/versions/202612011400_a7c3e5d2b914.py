"""Add tc2_admin_id, tc2_admin_active and tc2_admin_email to contact

Revision ID: a7c3e5d2b914
Revises: 3900ef0be49f
Create Date: 2026-12-01 14:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a7c3e5d2b914'
down_revision: Union[str, Sequence[str], None] = '3900ef0be49f'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('contact', sa.Column('tc2_admin_id', sa.Integer(), nullable=True))
    op.create_index(op.f('ix_contact_tc2_admin_id'), 'contact', ['tc2_admin_id'], unique=True)
    op.add_column('contact', sa.Column('tc2_admin_active', sa.Boolean(), nullable=True))
    op.add_column('contact', sa.Column('tc2_admin_email', sa.String(length=255), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('contact', 'tc2_admin_email')
    op.drop_column('contact', 'tc2_admin_active')
    op.drop_index(op.f('ix_contact_tc2_admin_id'), table_name='contact')
    op.drop_column('contact', 'tc2_admin_id')
