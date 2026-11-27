"""ARGOS DOMAIN POOL V2 — reservation registry.

Revision ID: d02a7b26c901
Revises: 5b7e2c1d9a40
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "d02a7b26c901"
down_revision = "5b7e2c1d9a40"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "argos_domain_reservations_v2",

        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
        ),

        sa.Column(
            "operation_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "argos_operations.id",
                ondelete="RESTRICT",
            ),
            nullable=False,
        ),

        sa.Column(
            "root_domain",
            sa.String(255),
            nullable=False,
        ),

        sa.Column(
            "hostname",
            sa.String(255),
            nullable=False,
        ),

        sa.Column(
            "slot",
            sa.Integer(),
            nullable=False,
        ),

        sa.Column(
            "status",
            sa.String(32),
            nullable=False,
            server_default="reserved",
        ),

        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),

        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),

        sa.UniqueConstraint(
            "operation_id",
            name="uq_argos_domain_v2_operation",
        ),

        sa.UniqueConstraint(
            "hostname",
            name="uq_argos_domain_v2_hostname",
        ),

        sa.UniqueConstraint(
            "root_domain",
            "slot",
            name="uq_argos_domain_v2_root_slot",
        ),

        sa.CheckConstraint(
            "slot BETWEEN 1 AND 10",
            name="ck_argos_domain_v2_slot",
        ),

        sa.CheckConstraint(
            "status IN ('reserved', 'deployed', 'verified', 'blocked')",
            name="ck_argos_domain_v2_status",
        ),
    )


def downgrade():
    op.drop_table("argos_domain_reservations_v2")
