"""add argos meta profile display name

Revision ID: 1554467e37dc
Revises: a5cbbdfd0e6a
Create Date: 2026-08-20 20:14:29.237929

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '1554467e37dc'
down_revision: Union[str, Sequence[str], None] = 'a5cbbdfd0e6a'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "argos_meta_profiles",
        sa.Column(
            "display_name",
            sa.String(length=180),
            nullable=True,
        ),
    )

def downgrade() -> None:
    op.drop_column(
        "argos_meta_profiles",
        "display_name",
    )
