"""allow control jobs without profile ref

Revision ID: 3f559542cf1f
Revises: b7c4e91a203f
Create Date: 2026-08-20

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "3f559542cf1f"
down_revision: Union[str, Sequence[str], None] = (
    "b7c4e91a203f"
)
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column(
        "argos_control_jobs",
        "profile_ref",
        existing_type=sa.String(
            length=180
        ),
        nullable=True,
    )


def downgrade() -> None:
    op.alter_column(
        "argos_control_jobs",
        "profile_ref",
        existing_type=sa.String(
            length=180
        ),
        nullable=False,
    )
