"""add argos bm admin

Revision ID: a5cbbdfd0e6a
Revises: 3f559542cf1f
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "a5cbbdfd0e6a"
down_revision = "3f559542cf1f"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "argos_bm_admin",

        sa.Column(
            "operation_id",
            postgresql.UUID(
                as_uuid=True
            ),
            nullable=False,
        ),

        sa.Column(
            "status",
            sa.String(length=30),
            nullable=False,
            server_default="available",
        ),

        sa.Column(
            "discard_reason",
            sa.Text(),
            nullable=True,
        ),

        sa.Column(
            "discarded_at",
            sa.DateTime(
                timezone=True
            ),
            nullable=True,
        ),

        sa.Column(
            "notes",
            sa.Text(),
            nullable=True,
        ),

        sa.Column(
            "id",
            postgresql.UUID(
                as_uuid=True
            ),
            nullable=False,
        ),

        sa.Column(
            "created_at",
            sa.DateTime(
                timezone=True
            ),
            server_default=sa.text(
                "now()"
            ),
            nullable=False,
        ),

        sa.Column(
            "updated_at",
            sa.DateTime(
                timezone=True
            ),
            server_default=sa.text(
                "now()"
            ),
            nullable=False,
        ),

        sa.ForeignKeyConstraint(
            ["operation_id"],
            ["argos_operations.id"],
            ondelete="CASCADE",
        ),

        sa.PrimaryKeyConstraint(
            "id"
        ),

        sa.UniqueConstraint(
            "operation_id",
            name=(
                "uq_argos_bm_admin_"
                "operation_id"
            ),
        ),
    )

    op.create_index(
        "ix_argos_bm_admin_operation_id",
        "argos_bm_admin",
        ["operation_id"],
        unique=True,
    )

    op.create_index(
        "ix_argos_bm_admin_status",
        "argos_bm_admin",
        ["status"],
        unique=False,
    )


def downgrade():
    op.drop_index(
        "ix_argos_bm_admin_status",
        table_name="argos_bm_admin",
    )

    op.drop_index(
        "ix_argos_bm_admin_operation_id",
        table_name="argos_bm_admin",
    )

    op.drop_table(
        "argos_bm_admin"
    )
