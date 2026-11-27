from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
)
from sqlalchemy import UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import BaseModel


class ArgosOperation(BaseModel):
    __tablename__ = "argos_operations"

    company_name: Mapped[str] = mapped_column(
        String(180),
        nullable=False,
    )

    client_slug: Mapped[str] = mapped_column(
        String(180),
        nullable=False,
        unique=True,
        index=True,
    )

    status: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        default="active",
        server_default="active",
        index=True,
    )

    current_step: Mapped[str] = mapped_column(
        String(60),
        nullable=False,
        default="CREATED",
        server_default="CREATED",
        index=True,
    )

    domain_candidates: Mapped[list] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )

    domain: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
    )

    site_url: Mapped[str | None] = mapped_column(
        String(500),
        nullable=True,
    )

    business_id: Mapped[str | None] = mapped_column(
        String(120),
        nullable=True,
    )

    @property
    def institutional_email(
        self,
    ) -> str | None:
        domain = str(
            self.domain or ""
        ).strip().lower()

        if not domain:
            return None

        return "contato@" + domain

    last_message: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    company_data: Mapped[dict | None] = mapped_column(
        JSON,
        nullable=True,
    )

    company_data_confirmed_at: Mapped[
        datetime | None
    ] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    legacy_reconciliation_status: Mapped[
        str | None
    ] = mapped_column(
        String(40),
        nullable=True,
        index=True,
    )

    legacy_source: Mapped[
        str | None
    ] = mapped_column(
        String(180),
        nullable=True,
    )

    legacy_evidence: Mapped[
        dict | None
    ] = mapped_column(
        JSON,
        nullable=True,
    )

    legacy_reconciled_at: Mapped[
        datetime | None
    ] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    created_by_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(
            "users.id",
            ondelete="SET NULL",
        ),
        nullable=True,
        index=True,
    )


class ArgosIntake(BaseModel):

    __tablename__ = "argos_intakes"

    document_type: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        default="CNPJ_CARD",
        server_default="CNPJ_CARD",
        index=True,
    )

    status: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        default="parsed",
        server_default="parsed",
        index=True,
    )

    original_filename: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
    )

    object_key: Mapped[str] = mapped_column(
        String(700),
        nullable=False,
        unique=True,
    )

    mime_type: Mapped[str] = mapped_column(
        String(120),
        nullable=False,
    )

    size_bytes: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )

    extracted_text: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    extracted_data: Mapped[dict | None] = mapped_column(
        JSON,
        nullable=True,
    )

    parse_error: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    operation_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(
            "argos_operations.id",
            ondelete="SET NULL",
        ),
        nullable=True,
        index=True,
    )

    confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    created_by_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(
            "users.id",
            ondelete="SET NULL",
        ),
        nullable=True,
        index=True,
    )


class ArgosCnpjBatch(BaseModel):

    """
    Lote de CNPJs importado por planilha.

    Não substitui ArgosIntake.
    Não cria operação automaticamente.
    """

    __tablename__ = "argos_cnpj_batches"

    status: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        default="parsed",
        server_default="parsed",
        index=True,
    )

    original_filename: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
    )

    object_key: Mapped[str] = mapped_column(
        String(700),
        nullable=False,
        unique=True,
    )

    mime_type: Mapped[str] = mapped_column(
        String(120),
        nullable=False,
    )

    size_bytes: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )

    total_rows: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )

    valid_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )

    duplicate_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )

    invalid_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )

    created_by_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(
            "users.id",
            ondelete="SET NULL",
        ),
        nullable=True,
        index=True,
    )


class ArgosCnpjBatchItem(BaseModel):

    """
    Uma linha da planilha de CNPJs.

    status esperado:
    - pending
    - duplicate
    - invalid
    - processing
    - completed
    - failed
    """

    __tablename__ = "argos_cnpj_batch_items"

    batch_id: Mapped[UUID] = mapped_column(
        ForeignKey(
            "argos_cnpj_batches.id",
            ondelete="CASCADE",
        ),
        nullable=False,
        index=True,
    )

    row_number: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )

    cnpj_original: Mapped[str] = mapped_column(
        String(80),
        nullable=False,
    )

    cnpj_normalized: Mapped[str | None] = mapped_column(
        String(14),
        nullable=True,
        index=True,
    )

    status: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        default="pending",
        server_default="pending",
        index=True,
    )

    error: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    operation_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(
            "argos_operations.id",
            ondelete="SET NULL",
        ),
        nullable=True,
        index=True,
    )



class ArgosJob(BaseModel):
    __tablename__ = "argos_jobs"

    operation_id: Mapped[UUID] = mapped_column(
        ForeignKey(
            "argos_operations.id",
            ondelete="CASCADE",
        ),
        nullable=False,
        index=True,
    )

    action: Mapped[str] = mapped_column(
        String(80),
        nullable=False,
        index=True,
    )

    status: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        default="queued",
        server_default="queued",
        index=True,
    )

    payload: Mapped[dict] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )

    result: Mapped[dict | None] = mapped_column(
        JSON,
        nullable=True,
    )

    error: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    worker_id: Mapped[str | None] = mapped_column(
        String(180),
        nullable=True,
    )

    claimed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )



class ArgosControlJob(BaseModel):
    """
    Job global do control plane do Argos.

    Diferente de ArgosJob, NÃO pertence
    a uma empresa/operação específica.
    """

    __tablename__ = "argos_control_jobs"

    action: Mapped[str] = mapped_column(
        String(80),
        nullable=False,
        index=True,
    )

    profile_ref: Mapped[str | None] = mapped_column(
        String(180),
        nullable=True,
        index=True,
    )

    status: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        default="queued",
        server_default="queued",
        index=True,
    )

    payload: Mapped[dict] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )

    result: Mapped[dict | None] = mapped_column(
        JSON,
        nullable=True,
    )

    error: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    worker_id: Mapped[str | None] = mapped_column(
        String(180),
        nullable=True,
    )

    claimed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )


class ArgosMetaProfile(BaseModel):
    """
    Perfil Meta interno do Argos.

    Totalmente separado do estoque comercial
    inventory_items / products / purchases.
    """

    __tablename__ = "argos_meta_profiles"

    label: Mapped[str] = mapped_column(
        String(180),
        nullable=False,
    )

    display_name: Mapped[str | None] = mapped_column(
        String(180),
        nullable=True,
    )

    facebook_id: Mapped[str | None] = mapped_column(
        String(120),
        nullable=True,
        index=True,
    )

    profile_ref: Mapped[str] = mapped_column(
        String(180),
        nullable=False,
        unique=True,
        index=True,
    )

    allocation_order: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        unique=True,
        index=True,
    )

    status: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        default="available",
        server_default="available",
        index=True,
    )

    capacity: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default="1",
    )

    encrypted_payload: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )

    notes: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )


class ArgosMetaAssignment(BaseModel):
    """
    Relação auditável:

        operação/empresa
              ↕
        perfil Meta interno
    """

    __tablename__ = "argos_meta_assignments"

    __table_args__ = (
        UniqueConstraint(
            "operation_id",
            "meta_profile_id",
            name=(
                "uq_argos_meta_assignment_"
                "operation_profile"
            ),
        ),
    )

    operation_id: Mapped[UUID] = mapped_column(
        ForeignKey(
            "argos_operations.id",
            ondelete="CASCADE",
        ),
        nullable=False,
        index=True,
    )

    meta_profile_id: Mapped[UUID] = mapped_column(
        ForeignKey(
            "argos_meta_profiles.id",
            ondelete="RESTRICT",
        ),
        nullable=False,
        index=True,
    )

    status: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        default="reserved",
        server_default="reserved",
        index=True,
    )

    reserved_at: Mapped[
        datetime | None
    ] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    login_completed_at: Mapped[
        datetime | None
    ] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    released_at: Mapped[
        datetime | None
    ] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    business_id: Mapped[str | None] = mapped_column(
        String(120),
        nullable=True,
    )

    last_error: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )



# =====================================================================
# ARGOS_IPROYAL_PURCHASE_JOURNAL_V1
#
# Journal durável da operação cobrável de proxy IPRoyal.
#
# Objetivo:
# - existir ANTES de qualquer POST cobrável;
# - 1 compra por operation_id;
# - 1 compra por profile_ref;
# - provider_order_id único quando conhecido;
# - permitir STOP seguro em estado uncertain;
# - nunca armazenar credenciais do proxy em claro.
#
# Estados previstos:
# prepared
# posting
# confirmed
# persisted
# adspower_queued
# uncertain
# failed
# =====================================================================


class ArgosProxyPurchaseJournal(BaseModel):
    __tablename__ = "argos_proxy_purchase_journals"

    __table_args__ = (
        UniqueConstraint(
            "operation_id",
            name=(
                "uq_argos_proxy_purchase_journal_"
                "operation_id"
            ),
        ),
        UniqueConstraint(
            "profile_ref",
            name=(
                "uq_argos_proxy_purchase_journal_"
                "profile_ref"
            ),
        ),
        UniqueConstraint(
            "provider_order_id",
            name=(
                "uq_argos_proxy_purchase_journal_"
                "provider_order_id"
            ),
        ),
    )

    operation_id: Mapped[UUID] = mapped_column(
        ForeignKey(
            "argos_operations.id",
            ondelete="CASCADE",
        ),
        nullable=False,
        index=True,
    )

    profile_ref: Mapped[str] = mapped_column(
        String(180),
        ForeignKey(
            "argos_meta_profiles.profile_ref",
            ondelete="RESTRICT",
        ),
        nullable=False,
        index=True,
    )

    provider: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        default="iproyal",
        server_default="iproyal",
        index=True,
    )

    status: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        default="prepared",
        server_default="prepared",
        index=True,
    )

    requested_city: Mapped[str] = mapped_column(
        String(180),
        nullable=False,
    )

    requested_state: Mapped[str] = mapped_column(
        String(10),
        nullable=False,
    )

    resolved_city: Mapped[str | None] = mapped_column(
        String(180),
        nullable=True,
    )

    resolved_state: Mapped[str | None] = mapped_column(
        String(10),
        nullable=True,
    )

    geo_match: Mapped[str | None] = mapped_column(
        String(40),
        nullable=True,
        index=True,
    )

    location_id: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )

    location_name: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
    )

    location_path: Mapped[str | None] = mapped_column(
        String(500),
        nullable=True,
    )

    price_usd: Mapped[str | None] = mapped_column(
        String(40),
        nullable=True,
    )

    provider_order_id: Mapped[str | None] = mapped_column(
        String(180),
        nullable=True,
        index=True,
    )

    attempt_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )

    posting_started_at: Mapped[
        datetime | None
    ] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    confirmed_at: Mapped[
        datetime | None
    ] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    persisted_at: Mapped[
        datetime | None
    ] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    adspower_queued_at: Mapped[
        datetime | None
    ] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    uncertain_at: Mapped[
        datetime | None
    ] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    last_error: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )



# =====================================================================
# ARGOS_PROXY_POOL_V1
# Pool persistente de proxies do Argos.
#
# Credenciais NÃO são armazenadas em colunas abertas.
# username/password ficam exclusivamente no encrypted_payload,
# usando o mesmo mecanismo criptográfico dos perfis Meta.
# =====================================================================

class ArgosProxy(BaseModel):
    __tablename__ = "argos_proxies"

    provider: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        default="iproyal",
        server_default="iproyal",
        index=True,
    )

    protocol: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="http",
        server_default="http",
    )

    host: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        index=True,
    )

    port: Mapped[str] = mapped_column(
        String(10),
        nullable=False,
    )

    country: Mapped[str] = mapped_column(
        String(10),
        nullable=False,
        default="BR",
        server_default="BR",
    )

    status: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        default="available",
        server_default="available",
        index=True,
    )

    assigned_profile_ref: Mapped[str | None] = mapped_column(
        String(180),
        nullable=True,
        index=True,
    )

    adspower_proxy_id: Mapped[str | None] = mapped_column(
        String(180),
        nullable=True,
        index=True,
    )

    encrypted_payload: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )

    assigned_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    last_error: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
