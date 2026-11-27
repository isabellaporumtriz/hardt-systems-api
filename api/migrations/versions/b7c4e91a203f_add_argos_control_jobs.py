"""add argos control jobs

Revision ID: b7c4e91a203f
Revises: 8953057ea0a6
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "b7c4e91a203f"
down_revision = "8953057ea0a6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "argos_control_jobs",
        sa.Column(
            "action",
            sa.String(length=80),
            nullable=False,
        ),
        sa.Column(
            "profile_ref",
            sa.String(length=180),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.String(length=40),
            server_default="queued",
            nullable=False,
        ),
        sa.Column(
            "payload",
            postgresql.JSON(
                astext_type=sa.Text()
            ),
            nullable=False,
        ),
        sa.Column(
            "result",
            postgresql.JSON(
                astext_type=sa.Text()
            ),
            nullable=True,
        ),
        sa.Column(
            "error",
            sa.Text(),
            nullable=True,
        ),
        sa.Column(
            "worker_id",
            sa.String(length=180),
            nullable=True,
        ),
        sa.Column(
            "claimed_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.Column(
            "finished_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint(
            "id",
        ),
    )

    op.create_index(
        "ix_argos_control_jobs_action",
        "argos_control_jobs",
        ["action"],
        unique=False,
    )

    op.create_index(
        "ix_argos_control_jobs_profile_ref",
        "argos_control_jobs",
        ["profile_ref"],
        unique=False,
    )

    op.create_index(
        "ix_argos_control_jobs_status",
        "argos_control_jobs",
        ["status"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_argos_control_jobs_status",
        table_name="argos_control_jobs",
    )

    op.drop_index(
        "ix_argos_control_jobs_profile_ref",
        table_name="argos_control_jobs",
    )

    op.drop_index(
        "ix_argos_control_jobs_action",
        table_name="argos_control_jobs",
    )

    op.drop_table(
        "argos_control_jobs",
    )
