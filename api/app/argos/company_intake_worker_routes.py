from __future__ import annotations

import logging

from typing import Any
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
)
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.argos.company_intake import (
    ArgosCompanyIntakeError,
    claim_next_company_item,
    complete_company_item,
    fail_company_item,
)

from app.argos.city_profile_allocator import (
    reserve_city_profile_for_operation,
)
from app.argos.iproyal_purchase_state_machine import (
    prepare_purchase_journal,
    run_purchase_state_machine_once,
)
from app.argos.worker_routes import (
    require_worker_token,
)
from app.core.database import get_db


logger = logging.getLogger(__name__)


router = APIRouter(
    prefix="/argos-company-intake-worker",
    tags=["Argos Company Intake Worker"],
)


class CompanyIntakeClaimRequest(BaseModel):
    batch_id: UUID


class CompanyIntakeCompleteRequest(BaseModel):
    company_data: dict[str, Any]


class CompanyIntakeFailRequest(BaseModel):
    error: str = Field(
        min_length=1,
        max_length=5000,
    )


@router.post(
    "/claim",
    dependencies=[
        Depends(
            require_worker_token
        )
    ],
)
def claim(
    payload: CompanyIntakeClaimRequest,
    db: Session = Depends(get_db),
):
    try:
        item = claim_next_company_item(
            db,
            batch_id=payload.batch_id,
        )

    except ArgosCompanyIntakeError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc

    if item is None:
        return {
            "item": None,
        }

    return {
        "item": {
            "id": str(
                item.id
            ),
            "batch_id": str(
                item.batch_id
            ),
            "row_number": (
                item.row_number
            ),
            "cnpj_original": (
                item.cnpj_original
            ),
            "cnpj_normalized": (
                item.cnpj_normalized
            ),
            "status": (
                item.status
            ),
        }
    }


@router.post(
    "/items/{item_id}/complete",
    dependencies=[
        Depends(
            require_worker_token
        )
    ],
)
def complete(
    item_id: UUID,
    payload: CompanyIntakeCompleteRequest,
    db: Session = Depends(get_db),
):
    try:
        item, operation = (
            complete_company_item(
                db,
                item_id=item_id,
                company_data=(
                    payload.company_data
                ),
            )
        )

        # =============================================================
        # ARGOS_IPROYAL_PURCHASE_PREPARE_WIRING_V1
        #
        # Só roda DEPOIS de complete_company_item() ter persistido:
        #
        #   operation
        #   item completed
        #   ArgosMetaAssignment reserved
        #   CITY_PROXY_PENDING
        #
        # Nesta versão:
        #
        #   - prepara journal;
        #   - preview IPRoyal é apenas consulta;
        #   - runner usa guards default=False;
        #   - NÃO compra proxy;
        #   - NÃO cria AdsPower.
        #
        # Falha aqui NÃO transforma CNPJ concluído em failed.
        # =============================================================

        if (
            str(
                operation.current_step
                or ""
            ).strip().upper()
            == "CITY_PROXY_PENDING"
        ):
            company_data = (
                operation.company_data
                if isinstance(
                    operation.company_data,
                    dict,
                )
                else {}
            )

            city = " ".join(
                str(
                    company_data.get(
                        "cidade"
                    )
                    or ""
                ).split()
            )

            state = str(
                company_data.get(
                    "estado"
                )
                or ""
            ).strip().upper()

            try:
                preflight = (
                    reserve_city_profile_for_operation(
                        db,
                        operation_id=
                            operation.id,
                        city=city,
                        state=state,
                    )
                )

                preflight_mode = str(
                    preflight.get(
                        "mode"
                    )
                    or ""
                ).strip().upper()

                if (
                    preflight_mode
                    != "NEW_CITY_PROXY"
                ):
                    raise RuntimeError(
                        "CITY_PROXY_POSTCOMMIT_MODE_INVALID:"
                        + preflight_mode
                    )

                profile_ref = str(
                    preflight.get(
                        "profile_ref"
                    )
                    or ""
                ).strip()

                if not profile_ref:
                    raise RuntimeError(
                        "CITY_PROXY_POSTCOMMIT_PROFILE_REF_REQUIRED"
                    )

                # O allocator não commita.
                # Fecha a transação antes do preview HTTP.
                db.commit()

                journal = (
                    prepare_purchase_journal(
                        db,
                        operation_id=
                            operation.id,
                        profile_ref=
                            profile_ref,
                        city=city,
                        state=state,
                    )
                )

                guarded = (
                    run_purchase_state_machine_once(
                        db,
                        operation_id=
                            operation.id,
                    )
                )

                if (
                    str(
                        guarded.get(
                            "action"
                        )
                        or ""
                    ).strip()
                    != "purchase_post_blocked_by_guard"
                ):
                    raise RuntimeError(
                        "CITY_PROXY_PURCHASE_GUARD_NOT_BLOCKED"
                    )

                logger.info(
                    "ARGOS_IPROYAL_PREPARED "
                    "operation_id=%s "
                    "profile_ref=%s "
                    "journal_status=%s "
                    "action=%s",
                    operation.id,
                    profile_ref,
                    journal.status,
                    guarded.get(
                        "action"
                    ),
                )

            except Exception:
                db.rollback()

                logger.exception(
                    "ARGOS_IPROYAL_PREPARE_AFTER_INTAKE_FAILED "
                    "operation_id=%s",
                    operation.id,
                )

    except ArgosCompanyIntakeError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc

    return {
        "item": {
            "id": str(
                item.id
            ),
            "status": (
                item.status
            ),
            "operation_id": str(
                item.operation_id
            ),
        },
        "operation": {
            "id": str(
                operation.id
            ),
            "company_name": (
                operation.company_name
            ),
            "client_slug": (
                operation.client_slug
            ),
            "current_step": (
                operation.current_step
            ),
            "domain_candidates": (
                operation.domain_candidates
            ),
            "company_data": (
                operation.company_data
            ),
        },
    }


@router.post(
    "/items/{item_id}/fail",
    dependencies=[
        Depends(
            require_worker_token
        )
    ],
)
def fail(
    item_id: UUID,
    payload: CompanyIntakeFailRequest,
    db: Session = Depends(get_db),
):
    try:
        item = fail_company_item(
            db,
            item_id=item_id,
            error=payload.error,
        )

    except ArgosCompanyIntakeError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc

    return {
        "item": {
            "id": str(
                item.id
            ),
            "status": (
                item.status
            ),
            "error": (
                item.error
            ),
        }
    }
