from __future__ import annotations

import re

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.argos.models import (
    ArgosCnpjBatch,
    ArgosCnpjBatchItem,
    ArgosOperation,
)

from app.argos.city_profile_allocator import (
    ArgosCityProfileError,
    reserve_city_profile_for_operation,
)

from app.argos.services import (
    create_new_company_domain_job,
    make_pool_domain_candidates,
    unique_client_slug,
)


class ArgosCompanyIntakeError(
    RuntimeError
):
    pass


def _cnpj_digits(
    value: str,
) -> str:
    return re.sub(
        r"\D",
        "",
        str(
            value or ""
        ),
    )


def claim_next_company_item(
    db: Session,
    *,
    batch_id: UUID,
) -> ArgosCnpjBatchItem | None:
    """
    Reserva exatamente 1 CNPJ pending
    do lote informado.

    ZERO ArgosJob.
    ZERO domínio.
    ZERO provider.
    """

    batch = db.get(
        ArgosCnpjBatch,
        batch_id,
    )

    if batch is None:
        raise ArgosCompanyIntakeError(
            "CNPJ_BATCH_NOT_FOUND"
        )

    item = db.scalar(
        select(
            ArgosCnpjBatchItem
        )
        .where(
            ArgosCnpjBatchItem.batch_id
            == batch_id,
            ArgosCnpjBatchItem.status
            == "pending",
            ArgosCnpjBatchItem.operation_id
            .is_(None),
        )
        .order_by(
            ArgosCnpjBatchItem.row_number
            .asc()
        )
        .with_for_update(
            skip_locked=True
        )
        .limit(1)
    )

    if item is None:
        return None

    item.status = "processing"
    item.error = None

    db.commit()
    db.refresh(
        item
    )

    return item


def complete_company_item(
    db: Session,
    *,
    item_id: UUID,
    company_data: dict,
) -> tuple[
    ArgosCnpjBatchItem,
    ArgosOperation,
]:
    """
    Recebe os dados encontrados pelo
    worker lateral e cria a operação real.

    A operação para em DOMAIN_READY.
    """

    item = db.get(
        ArgosCnpjBatchItem,
        item_id,
    )

    if item is None:
        raise ArgosCompanyIntakeError(
            "CNPJ_BATCH_ITEM_NOT_FOUND"
        )

    if item.status != "processing":
        raise ArgosCompanyIntakeError(
            "CNPJ_BATCH_ITEM_NOT_PROCESSING"
        )

    if item.operation_id is not None:
        raise ArgosCompanyIntakeError(
            "CNPJ_BATCH_ITEM_ALREADY_COMPLETED"
        )

    batch = db.get(
        ArgosCnpjBatch,
        item.batch_id,
    )

    if batch is None:
        raise ArgosCompanyIntakeError(
            "CNPJ_BATCH_NOT_FOUND"
        )

    data = dict(
        company_data or {}
    )

    returned_cnpj = _cnpj_digits(
        data.get(
            "cnpj",
            "",
        )
    )

    expected_cnpj = str(
        item.cnpj_normalized
        or ""
    ).strip()

    if (
        len(returned_cnpj) != 14
        or returned_cnpj
        != expected_cnpj
    ):
        raise ArgosCompanyIntakeError(
            "CNPJ_RESULT_MISMATCH"
        )

    razao_social = " ".join(
        str(
            data.get(
                "razao_social"
            )
            or ""
        ).split()
    )

    nome_fantasia = " ".join(
        str(
            data.get(
                "nome_fantasia"
            )
            or ""
        ).split()
    )

    if not razao_social:
        raise ArgosCompanyIntakeError(
            "RAZAO_SOCIAL_REQUIRED"
        )

    company_name = (
        nome_fantasia
        or razao_social
    )

    # Não confiamos no worker para
    # alterar o CNPJ correspondente
    # ao item reservado.
    data["cnpj"] = (
        item.cnpj_original
    )

    data["razao_social"] = (
        razao_social
    )

    data["nome_fantasia"] = (
        nome_fantasia
        or razao_social
    )

    operation = ArgosOperation(
        company_name=company_name,
        client_slug=(
            unique_client_slug(
                db,
                company_name,
            )
        ),
        status="active",
        current_step="DOMAIN_READY",
        domain_candidates=(
            make_pool_domain_candidates(
                db
            )
        ),
        domain=None,
        site_url=None,
        business_id=None,
        last_message=(
            "Empresa identificada pelo CNPJ. "
            "Pronta para a etapa de domínio."
        ),
        company_data=data,
        created_by_user_id=(
            batch.created_by_user_id
        ),
    )

    try:
        db.add(
            operation
        )

        # Gera ID e valida FKs/uniques
        # sem efetivar a transação.
        db.flush()

        item.operation_id = (
            operation.id
        )

        item.status = "completed"
        item.error = None

        # ==========================================================
        # ARGOS_COMPANY_INTAKE_CITY_PREFLIGHT_V1
        #
        # Company Intake NÃO entra mais diretamente em domínio.
        #
        # Primeiro:
        #
        #   empresa -> cidade/UF -> perfil Meta city-aware
        #
        # REUSE_SAME_CITY_PROXY:
        #   perfil/proxy já pronto
        #   -> libera BUY_DOMAIN com root dedicado
        #
        # NEW_CITY_PROXY:
        #   perfil virgem reservado
        #   -> para em CITY_PROXY_PENDING
        #
        # O provisionamento IPRoyal/AdsPower será ligado
        # separadamente, sem tocar nos winners Meta.
        # ==========================================================

        city = " ".join(
            str(
                data.get("cidade")
                or ""
            ).split()
        )

        state = str(
            data.get("estado")
            or ""
        ).strip().upper()

        if not city:
            raise ArgosCompanyIntakeError(
                "COMPANY_CITY_REQUIRED"
            )

        if not state:
            raise ArgosCompanyIntakeError(
                "COMPANY_STATE_REQUIRED"
            )

        try:
            city_preflight = (
                reserve_city_profile_for_operation(
                    db,
                    operation_id=operation.id,
                    city=city,
                    state=state,
                )
            )
        except ArgosCityProfileError as exc:
            raise ArgosCompanyIntakeError(
                str(exc)
            ) from exc

        preflight_mode = str(
            city_preflight.get("mode")
            or ""
        ).strip().upper()

        if (
            preflight_mode
            == "REUSE_SAME_CITY_PROXY"
        ):
            operation.current_step = (
                "DOMAIN_READY"
            )

            operation.last_message = (
                "Perfil Meta city-aware reservado. "
                "Proxy existente da mesma cidade reutilizado. "
                "Pronta para a etapa de domínio."
            )

            # ARGOS_NEW_COMPANY_DEDICATED_DOMAIN_V1
            # ARGOS_V2_ATOMIC_ENTRY_BRIDGE
            import os as _v2_os
            from app.argos.domain_atomic_handoff_v2 import (
                create_atomic_domain_handoff,
            )
            _v2_pilot_id = _v2_os.environ.get(
                'ARGOS_DOMAIN_V2_PILOT_OPERATION_ID', ''
            ).strip()
            # ARGOS_V2_ENTRY_FAIL_CLOSED
            # ARGOS_V2_CENTRAL_ENTRY_POLICY
            from app.argos.domain_entry_policy_v2 import (
                resolve_domain_entry_mode_v2,
            )
            if resolve_domain_entry_mode_v2(operation) == 'V2':
                # ARGOS_V2_ENTERPRISE_AUTHORIZATION_GUARD
                # ARGOS_V2_ENTERPRISE_AUTHORIZATION_LOOKUP
                from app.argos.enterprise_authorization_v2 import (
                    verify_enterprise_authorization_v2,
                )
                _v2_authorized = verify_enterprise_authorization_v2(
                    db,
                    operation=operation,
                )
                if not _v2_authorized:
                    raise RuntimeError('V2_ENTERPRISE_AUTHORIZATION_REQUIRED')
                create_atomic_domain_handoff(
                    session=db,
                    operation=operation,
                    verified_authorization=_v2_authorized,
                    enable_write=True,
                )
                db.commit()
            # ARGOS_V2_BLOCKED_NO_BUY_DOMAIN
            elif resolve_domain_entry_mode_v2(operation) == 'BLOCKED':
                raise RuntimeError('V2_OPERATION_NOT_IN_PILOT_SCOPE')
            else:
                create_new_company_domain_job(
                    db,
                    operation=operation,
                )

        elif (
            preflight_mode
            == "NEW_CITY_PROXY"
        ):
            operation.current_step = (
                "CITY_PROXY_PENDING"
            )

            operation.last_message = (
                "Perfil Meta city-aware reservado. "
                "Aguardando provisionamento do proxy "
                f"{city}/{state}."
            )

            # NÃO:
            # - compra proxy;
            # - cria AdsPower;
            # - inicia domínio;
            # - abre Meta.
            db.commit()

        else:
            raise ArgosCompanyIntakeError(
                "CITY_PREFLIGHT_MODE_INVALID"
            )

        db.refresh(
            operation
        )

        db.refresh(
            item
        )

    except Exception:
        db.rollback()
        raise

    return (
        item,
        operation,
    )


def fail_company_item(
    db: Session,
    *,
    item_id: UUID,
    error: str,
) -> ArgosCnpjBatchItem:
    item = db.get(
        ArgosCnpjBatchItem,
        item_id,
    )

    if item is None:
        raise ArgosCompanyIntakeError(
            "CNPJ_BATCH_ITEM_NOT_FOUND"
        )

    if item.status != "processing":
        raise ArgosCompanyIntakeError(
            "CNPJ_BATCH_ITEM_NOT_PROCESSING"
        )

    item.status = "failed"
    item.error = str(
        error or "UNKNOWN_ERROR"
    )[:5000]

    db.commit()
    db.refresh(
        item
    )

    return item
