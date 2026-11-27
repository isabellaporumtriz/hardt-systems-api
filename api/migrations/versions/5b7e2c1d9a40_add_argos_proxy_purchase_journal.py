"""add argos proxy purchase journal

Revision ID: 5b7e2c1d9a40
Revises: 1554467e37dc
Create Date: 2026-09-20

"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "5b7e2c1d9a40"
down_revision = "1554467e37dc"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "argos_proxy_purchase_journals",
        sa.Column(
            "operation_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),
        sa.Column(
            "profile_ref",
            sa.String(length=180),
            nullable=False,
        ),
        sa.Column(
            "provider",
            sa.String(length=40),
            server_default="iproyal",
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.String(length=40),
            server_default="prepared",
            nullable=False,
        ),
        sa.Column(
            "requested_city",
            sa.String(length=180),
            nullable=False,
        ),
        sa.Column(
            "requested_state",
            sa.String(length=10),
            nullable=False,
        ),
        sa.Column(
            "resolved_city",
            sa.String(length=180),
            nullable=True,
        ),
        sa.Column(
            "resolved_state",
            sa.String(length=10),
            nullable=True,
        ),
        sa.Column(
            "geo_match",
            sa.String(length=40),
            nullable=True,
        ),
        sa.Column(
            "location_id",
            sa.Integer(),
            nullable=True,
        ),
        sa.Column(
            "location_name",
            sa.String(length=255),
            nullable=True,
        ),
        sa.Column(
            "location_path",
            sa.String(length=500),
            nullable=True,
        ),
        sa.Column(
            "price_usd",
            sa.String(length=40),
            nullable=True,
        ),
        sa.Column(
            "provider_order_id",
            sa.String(length=180),
            nullable=True,
        ),
        sa.Column(
            "attempt_count",
            sa.Integer(),
            server_default="0",
            nullable=False,
        ),
        sa.Column(
            "posting_started_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.Column(
            "confirmed_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.Column(
            "persisted_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.Column(
            "adspower_queued_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.Column(
            "uncertain_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.Column(
            "last_error",
            sa.Text(),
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
        sa.ForeignKeyConstraint(
            ["operation_id"],
            ["argos_operations.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["profile_ref"],
            ["argos_meta_profiles.profile_ref"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "operation_id",
            name=(
                "uq_argos_proxy_purchase_journal_"
                "operation_id"
            ),
        ),
        sa.UniqueConstraint(
            "profile_ref",
            name=(
                "uq_argos_proxy_purchase_journal_"
                "profile_ref"
            ),
        ),
        sa.UniqueConstraint(
            "provider_order_id",
            name=(
                "uq_argos_proxy_purchase_journal_"
                "provider_order_id"
            ),
        ),
    )

    op.create_index(
        "ix_argos_proxy_purchase_journals_operation_id",
        "argos_proxy_purchase_journals",
        ["operation_id"],
        unique=True,
    )

    op.create_index(
        "ix_argos_proxy_purchase_journals_profile_ref",
        "argos_proxy_purchase_journals",
        ["profile_ref"],
        unique=True,
    )

    op.create_index(
        "ix_argos_proxy_purchase_journals_provider",
        "argos_proxy_purchase_journals",
        ["provider"],
        unique=False,
    )

    op.create_index(
        "ix_argos_proxy_purchase_journals_status",
        "argos_proxy_purchase_journals",
        ["status"],
        unique=False,
    )

    op.create_index(
        "ix_argos_proxy_purchase_journals_geo_match",
        "argos_proxy_purchase_journals",
        ["geo_match"],
        unique=False,
    )

    op.create_index(
        "ix_argos_proxy_purchase_journals_provider_order_id",
        "argos_proxy_purchase_journals",
        ["provider_order_id"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_argos_proxy_purchase_journals_provider_order_id",
        table_name="argos_proxy_purchase_journals",
    )

    op.drop_index(
        "ix_argos_proxy_purchase_journals_geo_match",
        table_name="argos_proxy_purchase_journals",
    )

    op.drop_index(
        "ix_argos_proxy_purchase_journals_status",
        table_name="argos_proxy_purchase_journals",
    )

    op.drop_index(
        "ix_argos_proxy_purchase_journals_provider",
        table_name="argos_proxy_purchase_journals",
    )

    op.drop_index(
        "ix_argos_proxy_purchase_journals_profile_ref",
        table_name="argos_proxy_purchase_journals",
    )

    op.drop_index(
        "ix_argos_proxy_purchase_journals_operation_id",
        table_name="argos_proxy_purchase_journals",
    )

    op.drop_table(
        "argos_proxy_purchase_journals"
    )
