from __future__ import annotations

# =====================================================================
# ARGOS_IPROYAL_PURCHASE_STATE_MACHINE_V1
#
# Máquina persistente e crash-safe para compra de proxy IPRoyal.
#
# ESTADOS:
#
#   prepared
#       ↓
#   posting
#       ↓
#   confirmed
#       ↓
#   persisted
#       ↓
#   adspower_queued
#
# ESTADO TERMINAL DE SEGURANÇA:
#
#   uncertain
#
# REGRA ABSOLUTA:
#
# Se uma tentativa já entrou em "posting" e NÃO existe
# provider_order_id persistido, esta máquina NUNCA executa
# outro POST automaticamente.
#
# Isso cobre a janela:
#
#   COMMIT posting
#       ↓
#   POST /orders
#       ↓
#   processo morre antes de persistir order_id
#
# Nesse cenário não é possível saber com segurança se houve cobrança.
# Segurança financeira vence disponibilidade.
#
# IMPORTANTE:
#
# - importar este módulo NÃO executa rede;
# - importar este módulo NÃO grava banco;
# - nenhuma função é ligada automaticamente ao company_intake;
# - run_purchase_state_machine_once() bloqueia POST por default;
# - run_purchase_state_machine_once() bloqueia AdsPower por default.
# =====================================================================

import os

from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.argos.city_profile_allocator import (
    ACTIVE_ASSIGNMENT_STATUSES,
    get_profile_proxy,
    persist_purchased_city_proxy,
)
from app.argos.control_jobs import (
    ACTION_IMPORT_ADSPOWER_PROFILE,
)
from app.argos.iproyal_city_proxy import (
    DEFAULT_MAX_PRICE_USD,
    confirmed_city_proxy_order_to_purchase,
    fetch_city_proxy_order,
    post_city_proxy_order_once,
    preview_city_proxy,
)
from app.argos.models import (
    ArgosControlJob,
    ArgosMetaAssignment,
    ArgosMetaProfile,
    ArgosOperation,
    ArgosProxyPurchaseJournal,
)


STATUS_PREPARED = "prepared"
STATUS_POSTING = "posting"
STATUS_CONFIRMED = "confirmed"
STATUS_PERSISTED = "persisted"
STATUS_ADSPOWER_QUEUED = "adspower_queued"
STATUS_UNCERTAIN = "uncertain"

VALID_STATUSES = {
    STATUS_PREPARED,
    STATUS_POSTING,
    STATUS_CONFIRMED,
    STATUS_PERSISTED,
    STATUS_ADSPOWER_QUEUED,
    STATUS_UNCERTAIN,
}


class ArgosIPRoyalPurchaseStateError(
    RuntimeError
):
    pass


# =====================================================================
# ARGOS_IPROYAL_HARD_PURCHASE_LATCH_V1
#
# Segunda barreira independente do allow_purchase_post.
#
# Uma compra real somente pode alcançar o journal/barrier/rede quando:
#
#   ARGOS_IPROYAL_PURCHASE_ENABLED=1
#
# E:
#
#   ARGOS_IPROYAL_PURCHASE_OPERATION_ID
#       == operation_id desta chamada.
#
# Regra intencionalmente estrita:
#
# - default: CLOSED;
# - não aceita "true", "yes" etc.;
# - autorização é específica para UMA operation;
# - valida ANTES de carregar/travar/mutar o journal;
# - nenhum caller consegue contornar apenas passando
#   allow_purchase_post=True.
# =====================================================================

HARD_PURCHASE_ENABLE_ENV = (
    "ARGOS_IPROYAL_PURCHASE_ENABLED"
)

HARD_PURCHASE_OPERATION_ENV = (
    "ARGOS_IPROYAL_PURCHASE_OPERATION_ID"
)


def _require_hard_purchase_latch(
    operation_id: UUID,
) -> None:
    enabled = str(
        os.environ.get(
            HARD_PURCHASE_ENABLE_ENV,
            "",
        )
        or ""
    ).strip()

    if enabled != "1":
        raise ArgosIPRoyalPurchaseStateError(
            "IPROYAL_PURCHASE_HARD_LATCH_CLOSED"
        )

    authorized_operation_id = str(
        os.environ.get(
            HARD_PURCHASE_OPERATION_ENV,
            "",
        )
        or ""
    ).strip()

    if (
        authorized_operation_id
        != str(operation_id)
    ):
        raise ArgosIPRoyalPurchaseStateError(
            "IPROYAL_PURCHASE_OPERATION_NOT_AUTHORIZED"
        )


def _utcnow() -> datetime:
    return datetime.now(
        timezone.utc
    )


def _clean_city(
    value: Any,
) -> str:
    return " ".join(
        str(value or "").split()
    )


def _clean_state(
    value: Any,
) -> str:
    return str(
        value or ""
    ).strip().upper()


def _normalize_text(
    value: Any,
) -> str:
    import unicodedata

    text = unicodedata.normalize(
        "NFKD",
        str(value or ""),
    )

    return "".join(
        char
        for char in text
        if not unicodedata.combining(
            char
        )
    ).strip().casefold()


def _error_text(
    exc: BaseException,
) -> str:
    text = (
        f"{type(exc).__name__}:"
        f"{str(exc)}"
    )

    return text[:5000]


def _journal_preview(
    journal: ArgosProxyPurchaseJournal,
) -> dict[str, Any]:
    return {
        "location_id":
            journal.location_id,
        "location_name":
            journal.location_name
            or "",
        "location_path":
            journal.location_path
            or "",
        "requested_city":
            journal.requested_city,
        "requested_state":
            journal.requested_state,
        "resolved_city":
            journal.resolved_city
            or "",
        "resolved_state":
            journal.resolved_state
            or "",
        "geo_match":
            journal.geo_match
            or "",
        "price_usd":
            journal.price_usd
            or "",
        "max_price_usd":
            str(DEFAULT_MAX_PRICE_USD),
        "price_ok":
            True,
    }


def _load_journal(
    db: Session,
    *,
    operation_id: UUID,
) -> ArgosProxyPurchaseJournal:
    journal = db.scalar(
        select(
            ArgosProxyPurchaseJournal
        )
        .where(
            ArgosProxyPurchaseJournal.operation_id
            == operation_id
        )
        .limit(1)
    )

    if journal is None:
        raise ArgosIPRoyalPurchaseStateError(
            "PURCHASE_JOURNAL_NOT_FOUND"
        )

    return journal


def _load_locked_journal(
    db: Session,
    *,
    operation_id: UUID,
) -> ArgosProxyPurchaseJournal:
    journal = db.scalar(
        select(
            ArgosProxyPurchaseJournal
        )
        .where(
            ArgosProxyPurchaseJournal.operation_id
            == operation_id
        )
        .with_for_update()
        .limit(1)
    )

    if journal is None:
        raise ArgosIPRoyalPurchaseStateError(
            "PURCHASE_JOURNAL_NOT_FOUND"
        )

    return journal


def _validate_reserved_profile(
    db: Session,
    *,
    operation_id: UUID,
    profile_ref: str,
    city: str,
    state: str,
) -> tuple[
    ArgosOperation,
    ArgosMetaProfile,
    ArgosMetaAssignment,
]:
    profile_ref = str(
        profile_ref or ""
    ).strip()

    city = _clean_city(city)
    state = _clean_state(state)

    if not profile_ref:
        raise ArgosIPRoyalPurchaseStateError(
            "PROFILE_REF_REQUIRED"
        )

    if not city:
        raise ArgosIPRoyalPurchaseStateError(
            "COMPANY_CITY_REQUIRED"
        )

    if not state:
        raise ArgosIPRoyalPurchaseStateError(
            "COMPANY_STATE_REQUIRED"
        )

    operation = db.scalar(
        select(
            ArgosOperation
        )
        .where(
            ArgosOperation.id
            == operation_id
        )
        .with_for_update()
        .limit(1)
    )

    if operation is None:
        raise ArgosIPRoyalPurchaseStateError(
            "ARGOS_OPERATION_NOT_FOUND"
        )

    profile = db.scalar(
        select(
            ArgosMetaProfile
        )
        .where(
            ArgosMetaProfile.profile_ref
            == profile_ref
        )
        .with_for_update()
        .limit(1)
    )

    if profile is None:
        raise ArgosIPRoyalPurchaseStateError(
            "META_PROFILE_NOT_FOUND"
        )

    assignment = db.scalar(
        select(
            ArgosMetaAssignment
        )
        .where(
            ArgosMetaAssignment.operation_id
            == operation.id,
            ArgosMetaAssignment.meta_profile_id
            == profile.id,
            ArgosMetaAssignment.status.in_(
                tuple(
                    ACTIVE_ASSIGNMENT_STATUSES
                )
            ),
        )
        .with_for_update()
        .limit(1)
    )

    if assignment is None:
        raise ArgosIPRoyalPurchaseStateError(
            "ACTIVE_META_ASSIGNMENT_NOT_FOUND"
        )

    company_data = (
        operation.company_data
        if isinstance(
            operation.company_data,
            dict,
        )
        else {}
    )

    operation_city = _clean_city(
        company_data.get("cidade")
    )

    operation_state = _clean_state(
        company_data.get("estado")
    )

    if (
        operation_city
        and _normalize_text(
            operation_city
        )
        != _normalize_text(city)
    ):
        raise ArgosIPRoyalPurchaseStateError(
            "OPERATION_CITY_MISMATCH"
        )

    if (
        operation_state
        and _normalize_text(
            operation_state
        )
        != _normalize_text(state)
    ):
        raise ArgosIPRoyalPurchaseStateError(
            "OPERATION_STATE_MISMATCH"
        )

    existing_proxy = (
        get_profile_proxy(
            db,
            profile_ref=profile_ref,
        )
    )

    if existing_proxy is not None:
        raise ArgosIPRoyalPurchaseStateError(
            "PROFILE_ALREADY_HAS_PROXY"
        )

    return (
        operation,
        profile,
        assignment,
    )


def prepare_purchase_journal(
    db: Session,
    *,
    operation_id: UUID,
    profile_ref: str,
    city: str,
    state: str,
) -> ArgosProxyPurchaseJournal:
    """
    Prepara e persiste a intenção de compra.

    Faz preview READ-ONLY no provider.

    NÃO compra proxy.
    NÃO cria AdsPower job.
    """

    profile_ref = str(
        profile_ref or ""
    ).strip()

    city = _clean_city(city)
    state = _clean_state(state)

    if not profile_ref:
        raise ArgosIPRoyalPurchaseStateError(
            "PROFILE_REF_REQUIRED"
        )

    if not city:
        raise ArgosIPRoyalPurchaseStateError(
            "COMPANY_CITY_REQUIRED"
        )

    if not state:
        raise ArgosIPRoyalPurchaseStateError(
            "COMPANY_STATE_REQUIRED"
        )

    # -------------------------------------------------------------
    # READ-ONLY provider lookup.
    #
    # O preview acontece ANTES da transação de persistência,
    # evitando segurar row locks enquanto espera HTTP.
    # -------------------------------------------------------------

    preview = preview_city_proxy(
        city,
        state,
    )

    # -------------------------------------------------------------
    # Validação transacional da reserva real.
    # -------------------------------------------------------------

    (
        operation,
        profile,
        _assignment,
    ) = _validate_reserved_profile(
        db,
        operation_id=operation_id,
        profile_ref=profile_ref,
        city=city,
        state=state,
    )

    existing_by_operation = db.scalar(
        select(
            ArgosProxyPurchaseJournal
        )
        .where(
            ArgosProxyPurchaseJournal.operation_id
            == operation.id
        )
        .with_for_update()
        .limit(1)
    )

    existing_by_profile = db.scalar(
        select(
            ArgosProxyPurchaseJournal
        )
        .where(
            ArgosProxyPurchaseJournal.profile_ref
            == profile.profile_ref
        )
        .with_for_update()
        .limit(1)
    )

    if (
        existing_by_operation
        is not None
    ):
        if (
            existing_by_operation.profile_ref
            != profile.profile_ref
        ):
            raise ArgosIPRoyalPurchaseStateError(
                "PURCHASE_JOURNAL_OPERATION_PROFILE_CONFLICT"
            )

        if (
            _normalize_text(
                existing_by_operation.requested_city
            )
            != _normalize_text(city)
            or _clean_state(
                existing_by_operation.requested_state
            )
            != state
        ):
            raise ArgosIPRoyalPurchaseStateError(
                "PURCHASE_JOURNAL_OPERATION_GEO_CONFLICT"
            )

        return existing_by_operation

    if (
        existing_by_profile
        is not None
    ):
        if (
            existing_by_profile.operation_id
            != operation.id
        ):
            raise ArgosIPRoyalPurchaseStateError(
                "PURCHASE_JOURNAL_PROFILE_ALREADY_USED"
            )

        return existing_by_profile

    journal = (
        ArgosProxyPurchaseJournal(
            operation_id=
                operation.id,
            profile_ref=
                profile.profile_ref,
            provider="iproyal",
            status=STATUS_PREPARED,
            requested_city=
                str(
                    preview[
                        "requested_city"
                    ]
                ),
            requested_state=
                str(
                    preview[
                        "requested_state"
                    ]
                ),
            resolved_city=(
                str(
                    preview.get(
                        "resolved_city"
                    )
                    or ""
                )
                or None
            ),
            resolved_state=(
                str(
                    preview.get(
                        "resolved_state"
                    )
                    or ""
                )
                or None
            ),
            geo_match=
                str(
                    preview[
                        "geo_match"
                    ]
                ),
            location_id=
                int(
                    preview[
                        "location_id"
                    ]
                ),
            location_name=
                str(
                    preview.get(
                        "location_name"
                    )
                    or ""
                ),
            location_path=
                str(
                    preview.get(
                        "location_path"
                    )
                    or ""
                ),
            price_usd=
                str(
                    preview[
                        "price_usd"
                    ]
                ),
            provider_order_id=None,
            attempt_count=0,
            posting_started_at=None,
            confirmed_at=None,
            persisted_at=None,
            adspower_queued_at=None,
            uncertain_at=None,
            last_error=None,
        )
    )

    db.add(
        journal
    )

    db.commit()

    db.refresh(
        journal
    )

    return journal


def mark_posting_without_order_uncertain(
    db: Session,
    *,
    operation_id: UUID,
    reason: str = (
        "POSTING_WITHOUT_DURABLE_ORDER_ID"
    ),
) -> ArgosProxyPurchaseJournal:
    """
    Recuperação crash-safe.

    posting + provider_order_id NULL
    nunca volta para prepared.
    nunca faz novo POST.
    """

    journal = _load_locked_journal(
        db,
        operation_id=operation_id,
    )

    if journal.provider_order_id:
        return journal

    if journal.status == STATUS_UNCERTAIN:
        return journal

    if (
        journal.status
        != STATUS_POSTING
        and int(
            journal.attempt_count
            or 0
        )
        <= 0
    ):
        raise ArgosIPRoyalPurchaseStateError(
            "JOURNAL_NOT_IN_AMBIGUOUS_POST_STATE"
        )

    journal.status = (
        STATUS_UNCERTAIN
    )

    journal.uncertain_at = (
        journal.uncertain_at
        or _utcnow()
    )

    journal.last_error = str(
        reason or ""
    )[:5000]

    db.commit()

    db.refresh(
        journal
    )

    return journal


def post_prepared_purchase_once(
    db: Session,
    *,
    operation_id: UUID,
) -> ArgosProxyPurchaseJournal:
    """
    OPERAÇÃO COBRÁVEL.

    Exatamente UMA tentativa de POST para este journal.

    PRECONDITION:
        hard purchase latch autorizado
        prepared
        attempt_count == 0
        provider_order_id IS NULL

    Antes da rede:
        status = posting
        attempt_count = 1
        COMMIT

    Qualquer exceção sem order_id durável:
        uncertain
        NUNCA retry automático.
    """

    # HARD PURCHASE LATCH:
    #
    # Deliberadamente ANTES de:
    #
    # - SELECT FOR UPDATE;
    # - qualquer mutação do journal;
    # - attempt_count;
    # - posting_started_at;
    # - commit;
    # - POST /orders.
    _require_hard_purchase_latch(
        operation_id
    )

    journal = _load_locked_journal(
        db,
        operation_id=operation_id,
    )

    if journal.provider_order_id:
        return journal

    if journal.status == STATUS_UNCERTAIN:
        raise ArgosIPRoyalPurchaseStateError(
            "PURCHASE_STATE_UNCERTAIN_NO_AUTO_POST"
        )

    if (
        journal.status
        == STATUS_POSTING
    ):
        # ---------------------------------------------------------
        # Pode existir um POST real ainda em voo em outra execução.
        #
        # Portanto uma segunda entrada NÃO:
        # - muda o journal para uncertain;
        # - faz commit;
        # - tenta um segundo POST.
        #
        # Crash/stale é reconciliado somente pelo helper explícito
        # mark_posting_without_order_uncertain().
        # ---------------------------------------------------------
        raise ArgosIPRoyalPurchaseStateError(
            "PURCHASE_POST_IN_FLIGHT_OR_RECONCILIATION_REQUIRED"
        )

    if (
        int(
            journal.attempt_count
            or 0
        )
        > 0
    ):
        journal.status = (
            STATUS_UNCERTAIN
        )
        journal.uncertain_at = (
            journal.uncertain_at
            or _utcnow()
        )
        journal.last_error = (
            "POST_ALREADY_ATTEMPTED_WITHOUT_DURABLE_ORDER_ID"
        )
        db.commit()
        raise ArgosIPRoyalPurchaseStateError(
            "PURCHASE_POST_ALREADY_ATTEMPTED_NO_RETRY"
        )

    if (
        journal.status
        != STATUS_PREPARED
    ):
        raise ArgosIPRoyalPurchaseStateError(
            "PURCHASE_JOURNAL_NOT_PREPARED"
        )

    if int(
        journal.attempt_count
        or 0
    ) != 0:
        raise ArgosIPRoyalPurchaseStateError(
            "PURCHASE_ATTEMPT_COUNT_INVALID"
        )

    # -------------------------------------------------------------
    # DURABLE BARRIER PRÉ-COBRANÇA.
    # -------------------------------------------------------------

    journal.status = (
        STATUS_POSTING
    )

    journal.attempt_count = 1

    journal.posting_started_at = (
        _utcnow()
    )

    journal.last_error = None

    db.commit()

    db.refresh(
        journal
    )

    preview = _journal_preview(
        journal
    )

    # -------------------------------------------------------------
    # EXATAMENTE UM POST.
    #
    # O adapter já foi provado:
    # post_city_proxy_order_once()
    # possui 1 chamada direta de rede e zero retry.
    # -------------------------------------------------------------

    try:
        created = (
            post_city_proxy_order_once(
                preview
            )
        )
    except Exception as exc:
        # ---------------------------------------------------------
        # Depois do barrier "posting" qualquer falha sem order_id
        # é financeiramente ambígua.
        #
        # NÃO RETRY.
        # ---------------------------------------------------------

        try:
            db.rollback()

            current = (
                _load_locked_journal(
                    db,
                    operation_id=
                        operation_id,
                )
            )

            if (
                not current.provider_order_id
            ):
                current.status = (
                    STATUS_UNCERTAIN
                )

                current.uncertain_at = (
                    current.uncertain_at
                    or _utcnow()
                )

                current.last_error = (
                    _error_text(exc)
                )

                db.commit()

        except Exception:
            db.rollback()

        raise ArgosIPRoyalPurchaseStateError(
            "IPROYAL_POST_RESULT_UNCERTAIN_NO_RETRY"
        ) from exc

    order_id = str(
        created.get("order_id")
        or ""
    ).strip()

    if not order_id:
        # O adapter normalmente já bloqueia isso.
        # Mesmo assim, a máquina trata como ambíguo.
        db.rollback()

        current = _load_locked_journal(
            db,
            operation_id=operation_id,
        )

        current.status = (
            STATUS_UNCERTAIN
        )

        current.uncertain_at = (
            current.uncertain_at
            or _utcnow()
        )

        current.last_error = (
            "IPROYAL_POST_RETURNED_NO_ORDER_ID"
        )

        db.commit()

        raise ArgosIPRoyalPurchaseStateError(
            "IPROYAL_POST_RESULT_UNCERTAIN_NO_ORDER_ID"
        )

    # -------------------------------------------------------------
    # PRIMEIRA persistência depois do POST:
    # guardar order_id imediatamente.
    #
    # Ainda NÃO fazemos polling antes deste commit.
    # -------------------------------------------------------------

    current = _load_locked_journal(
        db,
        operation_id=operation_id,
    )

    if current.provider_order_id:
        if (
            current.provider_order_id
            != order_id
        ):
            raise ArgosIPRoyalPurchaseStateError(
                "PROVIDER_ORDER_ID_CONFLICT"
            )

        return current

    if (
        current.status
        != STATUS_POSTING
    ):
        raise ArgosIPRoyalPurchaseStateError(
            "PURCHASE_STATE_CHANGED_AFTER_POST"
        )

    current.provider_order_id = (
        order_id
    )

    current.last_error = None

    db.commit()

    db.refresh(
        current
    )

    return current


def fetch_and_persist_confirmed_purchase(
    db: Session,
    *,
    operation_id: UUID,
) -> dict[str, Any]:
    """
    Recovery/advance somente por order_id conhecido.

    Faz exatamente UM GET por chamada.

    Nunca executa POST.
    """

    journal = _load_journal(
        db,
        operation_id=operation_id,
    )

    if (
        journal.status
        == STATUS_UNCERTAIN
        and not journal.provider_order_id
    ):
        raise ArgosIPRoyalPurchaseStateError(
            "UNCERTAIN_PURCHASE_HAS_NO_ORDER_ID"
        )

    if (
        journal.status
        in {
            STATUS_PERSISTED,
            STATUS_ADSPOWER_QUEUED,
        }
    ):
        proxy = get_profile_proxy(
            db,
            profile_ref=
                journal.profile_ref,
        )

        if proxy is None:
            raise ArgosIPRoyalPurchaseStateError(
                "PERSISTED_JOURNAL_PROXY_MISSING"
            )

        return {
            "state":
                journal.status,
            "provider_status":
                "confirmed",
            "proxy_id":
                str(proxy.id),
            "profile_ref":
                journal.profile_ref,
            "operation_id":
                str(journal.operation_id),
            "idempotent":
                True,
        }

    order_id = str(
        journal.provider_order_id
        or ""
    ).strip()

    if not order_id:
        raise ArgosIPRoyalPurchaseStateError(
            "PROVIDER_ORDER_ID_REQUIRED"
        )

    preview = _journal_preview(
        journal
    )

    # -------------------------------------------------------------
    # EXATAMENTE UM GET.
    # -------------------------------------------------------------

    order = fetch_city_proxy_order(
        order_id
    )

    provider_status = str(
        order.get("status")
        or ""
    ).strip().lower()

    if (
        provider_status
        != "confirmed"
    ):
        return {
            "state":
                journal.status,
            "provider_status":
                provider_status,
            "order_id":
                order_id,
            "profile_ref":
                journal.profile_ref,
            "operation_id":
                str(journal.operation_id),
            "ready":
                False,
        }

    purchased = (
        confirmed_city_proxy_order_to_purchase(
            order=order,
            order_id=order_id,
            preview=preview,
        )
    )

    # -------------------------------------------------------------
    # CHECKPOINT DURÁVEL: CONFIRMED.
    #
    # Se morrer depois daqui e antes de persistir ArgosProxy,
    # recuperação usa o MESMO order_id via GET.
    # -------------------------------------------------------------

    current = _load_locked_journal(
        db,
        operation_id=operation_id,
    )

    if (
        str(
            current.provider_order_id
            or ""
        ).strip()
        != order_id
    ):
        raise ArgosIPRoyalPurchaseStateError(
            "PROVIDER_ORDER_ID_CHANGED"
        )

    if (
        current.status
        not in {
            STATUS_POSTING,
            STATUS_CONFIRMED,
            STATUS_PERSISTED,
            STATUS_ADSPOWER_QUEUED,
        }
    ):
        raise ArgosIPRoyalPurchaseStateError(
            "PURCHASE_STATE_INVALID_FOR_CONFIRMATION"
        )

    if current.status in {
        STATUS_PERSISTED,
        STATUS_ADSPOWER_QUEUED,
    }:
        proxy = get_profile_proxy(
            db,
            profile_ref=
                current.profile_ref,
        )

        if proxy is None:
            raise ArgosIPRoyalPurchaseStateError(
                "PERSISTED_JOURNAL_PROXY_MISSING"
            )

        return {
            "state":
                current.status,
            "provider_status":
                "confirmed",
            "proxy_id":
                str(proxy.id),
            "profile_ref":
                current.profile_ref,
            "operation_id":
                str(current.operation_id),
            "idempotent":
                True,
        }

    current.status = (
        STATUS_CONFIRMED
    )

    current.confirmed_at = (
        current.confirmed_at
        or _utcnow()
    )

    current.last_error = None

    db.commit()

    # -------------------------------------------------------------
    # Persistência do proxy + journal.persisted na MESMA transação.
    #
    # persist_purchased_city_proxy() não commita.
    # -------------------------------------------------------------

    try:
        current = (
            _load_locked_journal(
                db,
                operation_id=
                    operation_id,
            )
        )

        proxy = (
            persist_purchased_city_proxy(
                db,
                profile_ref=
                    current.profile_ref,
                purchased=purchased,
            )
        )

        current.status = (
            STATUS_PERSISTED
        )

        current.persisted_at = (
            current.persisted_at
            or _utcnow()
        )

        current.last_error = None

        db.commit()

        db.refresh(
            current
        )

        db.refresh(
            proxy
        )

    except Exception as exc:
        db.rollback()

        try:
            current = (
                _load_locked_journal(
                    db,
                    operation_id=
                        operation_id,
                )
            )

            if (
                current.status
                == STATUS_CONFIRMED
            ):
                current.last_error = (
                    _error_text(exc)
                )

                db.commit()

        except Exception:
            db.rollback()

        raise

    return {
        "state":
            STATUS_PERSISTED,
        "provider_status":
            "confirmed",
        "proxy_id":
            str(proxy.id),
        "profile_ref":
            current.profile_ref,
        "operation_id":
            str(current.operation_id),
        "idempotent":
            False,
    }


def _matching_import_job(
    *,
    job: ArgosControlJob,
    journal: ArgosProxyPurchaseJournal,
    proxy_id: str,
) -> bool:
    payload = (
        dict(job.payload)
        if isinstance(
            job.payload,
            dict,
        )
        else {}
    )

    return (
        str(
            job.profile_ref
            or ""
        ).strip()
        == journal.profile_ref
        and str(
            payload.get(
                "profile_ref"
            )
            or ""
        ).strip()
        == journal.profile_ref
        and str(
            payload.get(
                "proxy_id"
            )
            or ""
        ).strip()
        == proxy_id
        and str(
            payload.get(
                "operation_id"
            )
            or ""
        ).strip()
        == str(
            journal.operation_id
        )
        and str(
            payload.get(
                "resume_action"
            )
            or ""
        ).strip().upper()
        == "ALLOCATE_SUBDOMAIN"
    )


def queue_adspower_import(
    db: Session,
    *,
    operation_id: UUID,
) -> ArgosControlJob:
    """
    Enfileira IMPORT_ADSPOWER_PROFILE de forma transacional.

    NÃO compra proxy.

    Não cria segundo job se já existir job canônico
    queued/running/succeeded.

    Job failed NÃO é retryado automaticamente.
    """

    journal = _load_locked_journal(
        db,
        operation_id=operation_id,
    )

    if (
        journal.status
        not in {
            STATUS_PERSISTED,
            STATUS_ADSPOWER_QUEUED,
        }
    ):
        raise ArgosIPRoyalPurchaseStateError(
            "PURCHASE_NOT_PERSISTED_FOR_ADSPOWER"
        )

    proxy = get_profile_proxy(
        db,
        profile_ref=
            journal.profile_ref,
    )

    if proxy is None:
        raise ArgosIPRoyalPurchaseStateError(
            "PERSISTED_PROXY_NOT_FOUND"
        )

    proxy_id = str(
        proxy.id
    )

    jobs = list(
        db.scalars(
            select(
                ArgosControlJob
            )
            .where(
                ArgosControlJob.action
                == ACTION_IMPORT_ADSPOWER_PROFILE,
                ArgosControlJob.profile_ref
                == journal.profile_ref,
            )
            .order_by(
                ArgosControlJob.created_at.desc()
            )
        ).all()
    )

    for job in jobs:
        if not _matching_import_job(
            job=job,
            journal=journal,
            proxy_id=proxy_id,
        ):
            raise ArgosIPRoyalPurchaseStateError(
                "ADSPOWER_IMPORT_JOB_CONFLICT"
            )

        status = str(
            job.status or ""
        ).strip().lower()

        if status in {
            "queued",
            "running",
            "succeeded",
        }:
            journal.status = (
                STATUS_ADSPOWER_QUEUED
            )

            journal.adspower_queued_at = (
                journal.adspower_queued_at
                or _utcnow()
            )

            journal.last_error = None

            db.commit()

            db.refresh(
                job
            )

            return job

        if status == "failed":
            raise ArgosIPRoyalPurchaseStateError(
                "ADSPOWER_IMPORT_FAILED_MANUAL_RETRY_REQUIRED"
            )

        raise ArgosIPRoyalPurchaseStateError(
            "ADSPOWER_IMPORT_JOB_STATUS_UNKNOWN"
        )

    job = ArgosControlJob(
        action=
            ACTION_IMPORT_ADSPOWER_PROFILE,
        profile_ref=
            journal.profile_ref,
        status="queued",
        payload={
            "profile_ref":
                journal.profile_ref,
            "proxy_id":
                proxy_id,
            "operation_id":
                str(
                    journal.operation_id
                ),
            "resume_action":
                "ALLOCATE_SUBDOMAIN",
        },
    )

    db.add(
        job
    )

    journal.status = (
        STATUS_ADSPOWER_QUEUED
    )

    journal.adspower_queued_at = (
        journal.adspower_queued_at
        or _utcnow()
    )

    journal.last_error = None

    # -------------------------------------------------------------
    # Job + estado do journal no MESMO commit.
    # -------------------------------------------------------------

    db.commit()

    db.refresh(
        job
    )

    return job


def purchase_state_snapshot(
    db: Session,
    *,
    operation_id: UUID,
) -> dict[str, Any]:
    """
    Snapshot READ-ONLY do journal.
    """

    journal = _load_journal(
        db,
        operation_id=operation_id,
    )

    return {
        "operation_id":
            str(
                journal.operation_id
            ),
        "profile_ref":
            journal.profile_ref,
        "provider":
            journal.provider,
        "status":
            journal.status,
        "requested_city":
            journal.requested_city,
        "requested_state":
            journal.requested_state,
        "resolved_city":
            journal.resolved_city
            or "",
        "resolved_state":
            journal.resolved_state
            or "",
        "geo_match":
            journal.geo_match
            or "",
        "location_id":
            journal.location_id,
        "location_name":
            journal.location_name
            or "",
        "location_path":
            journal.location_path
            or "",
        "price_usd":
            journal.price_usd
            or "",
        "provider_order_id":
            journal.provider_order_id,
        "attempt_count":
            int(
                journal.attempt_count
                or 0
            ),
        "posting_started_at":
            journal.posting_started_at,
        "confirmed_at":
            journal.confirmed_at,
        "persisted_at":
            journal.persisted_at,
        "adspower_queued_at":
            journal.adspower_queued_at,
        "uncertain_at":
            journal.uncertain_at,
        "last_error":
            journal.last_error,
    }


def run_purchase_state_machine_once(
    db: Session,
    *,
    operation_id: UUID,
    allow_purchase_post: bool = False,
    allow_adspower_queue: bool = False,
) -> dict[str, Any]:
    """
    Executa NO MÁXIMO um avanço da máquina.

    Proteções default:
        allow_purchase_post=False
        allow_adspower_queue=False

    Portanto uma chamada acidental desta função
    NÃO cobra e NÃO cria browser profile.
    """

    journal = _load_journal(
        db,
        operation_id=operation_id,
    )

    status = str(
        journal.status or ""
    ).strip().lower()

    if status not in VALID_STATUSES:
        raise ArgosIPRoyalPurchaseStateError(
            "PURCHASE_STATUS_UNKNOWN:"
            + status
        )

    if status == STATUS_UNCERTAIN:
        return {
            "state":
                STATUS_UNCERTAIN,
            "action":
                "manual_reconciliation_required",
            "provider_order_id":
                journal.provider_order_id,
        }

    if status == STATUS_PREPARED:
        if not allow_purchase_post:
            return {
                "state":
                    STATUS_PREPARED,
                "action":
                    "purchase_post_blocked_by_guard",
            }

        updated = (
            post_prepared_purchase_once(
                db,
                operation_id=
                    operation_id,
            )
        )

        return {
            "state":
                updated.status,
            "action":
                "purchase_post_executed_once",
            "provider_order_id":
                updated.provider_order_id,
        }

    if status == STATUS_POSTING:
        if not journal.provider_order_id:
            # -----------------------------------------------------
            # Pode ser:
            #
            # 1. POST ainda em voo; ou
            # 2. crash após o durable barrier.
            #
            # O runner não consegue distinguir os dois casos.
            # Portanto NÃO altera o journal automaticamente.
            # -----------------------------------------------------
            return {
                "state":
                    STATUS_POSTING,
                "action":
                    "post_in_flight_or_reconciliation_required",
                "provider_order_id":
                    None,
            }

        return (
            fetch_and_persist_confirmed_purchase(
                db,
                operation_id=
                    operation_id,
            )
        )

    if status == STATUS_CONFIRMED:
        return (
            fetch_and_persist_confirmed_purchase(
                db,
                operation_id=
                    operation_id,
            )
        )

    if status == STATUS_PERSISTED:
        if not allow_adspower_queue:
            return {
                "state":
                    STATUS_PERSISTED,
                "action":
                    "adspower_queue_blocked_by_guard",
            }

        job = queue_adspower_import(
            db,
            operation_id=
                operation_id,
        )

        return {
            "state":
                STATUS_ADSPOWER_QUEUED,
            "action":
                "adspower_import_queued",
            "control_job_id":
                str(job.id),
        }

    if status == STATUS_ADSPOWER_QUEUED:
        return {
            "state":
                STATUS_ADSPOWER_QUEUED,
            "action":
                "waiting_for_control_job",
        }

    raise ArgosIPRoyalPurchaseStateError(
        "PURCHASE_STATE_UNREACHABLE"
    )
