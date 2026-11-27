from __future__ import annotations

from datetime import (
    datetime,
    timezone,
)

from sqlalchemy import (
    select,
)
from sqlalchemy.orm import Session

from app.argos.models import (
    ArgosCnpjBatch,
    ArgosControlJob,
    ArgosMetaProfile,
    ArgosOperation,
)


ACTION_OPEN_META_PROFILE = (
    "OPEN_META_PROFILE"
)

ACTION_IDENTIFY_META_PROFILE_NAME = (
    "IDENTIFY_META_PROFILE_NAME"
)

ACTION_COMPANY_INTAKE = (
    "COMPANY_INTAKE"
)


class ArgosControlJobError(
    RuntimeError
):
    pass


def create_open_meta_profile_job(
    db: Session,
    *,
    profile_ref: str,
) -> ArgosControlJob:
    profile_ref = str(
        profile_ref or ""
    ).strip()

    if not profile_ref:
        raise ArgosControlJobError(
            "PROFILE_REF_REQUIRED"
        )

    profile = db.scalar(
        select(
            ArgosMetaProfile
        ).where(
            ArgosMetaProfile.profile_ref
            == profile_ref
        )
    )

    if profile is None:
        raise ArgosControlJobError(
            "META_PROFILE_NOT_FOUND"
        )

    active = db.scalar(
        select(
            ArgosControlJob
        )
        .where(
            ArgosControlJob.action
            == ACTION_OPEN_META_PROFILE,
            ArgosControlJob.profile_ref
            == profile_ref,
            ArgosControlJob.status.in_(
                [
                    "queued",
                    "running",
                ]
            ),
        )
        .order_by(
            ArgosControlJob.created_at.desc()
        )
        .limit(1)
    )

    if active is not None:
        return active

    job = ArgosControlJob(
        action=ACTION_OPEN_META_PROFILE,
        profile_ref=profile.profile_ref,
        status="queued",
        payload={
            "profile_ref":
                profile.profile_ref,
        },
    )

    db.add(
        job
    )

    db.commit()
    db.refresh(
        job
    )

    return job


def create_identify_meta_profile_name_job(
    db: Session,
    *,
    profile_ref: str,
) -> ArgosControlJob:
    profile_ref = str(
        profile_ref or ""
    ).strip()

    if not profile_ref:
        raise ArgosControlJobError(
            "PROFILE_REF_REQUIRED"
        )

    profile = db.scalar(
        select(
            ArgosMetaProfile
        ).where(
            ArgosMetaProfile.profile_ref
            == profile_ref
        )
    )

    if profile is None:
        raise ArgosControlJobError(
            "META_PROFILE_NOT_FOUND"
        )

    active = db.scalar(
        select(
            ArgosControlJob
        )
        .where(
            ArgosControlJob.action
            == ACTION_IDENTIFY_META_PROFILE_NAME,
            ArgosControlJob.profile_ref
            == profile_ref,
            ArgosControlJob.status.in_(
                [
                    "queued",
                    "running",
                ]
            ),
        )
        .order_by(
            ArgosControlJob.created_at.desc()
        )
        .limit(1)
    )

    if active is not None:
        return active

    job = ArgosControlJob(
        action=(
            ACTION_IDENTIFY_META_PROFILE_NAME
        ),
        profile_ref=profile.profile_ref,
        status="queued",
        payload={
            "profile_ref":
                profile.profile_ref,
        },
    )

    db.add(
        job
    )

    db.commit()
    db.refresh(
        job
    )

    return job


def create_company_intake_job(
    db: Session,
    *,
    batch_id,
) -> ArgosControlJob:

    batch = db.get(
        ArgosCnpjBatch,
        batch_id,
    )

    if batch is None:
        raise ArgosControlJobError(
            "CNPJ_BATCH_NOT_FOUND"
        )

    if batch.status != "parsed":
        raise ArgosControlJobError(
            "CNPJ_BATCH_NOT_ACTIVE"
        )

    active = db.scalar(
        select(
            ArgosControlJob
        )
        .where(
            ArgosControlJob.action
            == ACTION_COMPANY_INTAKE,
            ArgosControlJob.status.in_(
                [
                    "queued",
                    "running",
                ]
            ),
        )
        .order_by(
            ArgosControlJob.created_at.desc()
        )
        .limit(1)
    )

    if active is not None:
        return active

    job = ArgosControlJob(
        action=ACTION_COMPANY_INTAKE,
        profile_ref=None,
        status="queued",
        payload={
            "batch_id": str(
                batch.id
            ),
        },
    )

    db.add(job)
    db.commit()
    db.refresh(job)

    return job


def claim_next_control_job(
    db: Session,
    *,
    worker_id: str,
) -> ArgosControlJob | None:
    worker_id = str(
        worker_id or ""
    ).strip()

    if not worker_id:
        raise ArgosControlJobError(
            "WORKER_ID_REQUIRED"
        )

    job = db.scalar(
        select(
            ArgosControlJob
        )
        .where(
            ArgosControlJob.status
            == "queued"
        )
        .order_by(
            ArgosControlJob.created_at.asc()
        )
        .with_for_update(
            skip_locked=True
        )
        .limit(1)
    )

    if job is None:
        return None

    job.status = "running"
    job.worker_id = worker_id
    job.claimed_at = datetime.now(
        timezone.utc
    )
    job.error = None

    db.commit()
    db.refresh(
        job
    )

    return job



# =====================================================================
# ARGOS_CITY_ADSPOWER_RESUME_BRIDGE_V1
#
# Callback idempotente:
#
# IMPORT_ADSPOWER_PROFILE concluído
#          ↓
# payload contém:
#   operation_id
#   resume_action=ALLOCATE_SUBDOMAIN (compatibilidade) / BUY_DOMAIN
#          ↓
# libera o pipeline Argos normal.
#
# Jobs antigos, sem esses campos, permanecem inalterados.
# =====================================================================

ACTION_IMPORT_ADSPOWER_PROFILE = (
    "IMPORT_ADSPOWER_PROFILE"
)


def _resume_operation_after_adspower_import(
    db: Session,
    *,
    job: ArgosControlJob,
) -> None:
    if (
        str(job.action or "").strip().upper()
        != ACTION_IMPORT_ADSPOWER_PROFILE
    ):
        return

    payload = (
        dict(job.payload)
        if isinstance(job.payload, dict)
        else {}
    )

    resume_action = (
        str(
            payload.get("resume_action")
            or ""
        )
        .strip()
        .upper()
    )

    # ARGOS_NEW_COMPANY_DEDICATED_DOMAIN_V1
    #
    # Compatibilidade:
    # jobs antigos ainda chegam com
    # resume_action=ALLOCATE_SUBDOMAIN.
    #
    # O valor antigo é aceito como sinal de
    # "retomar pipeline", mas o estágio criado
    # para empresa nova agora é sempre BUY_DOMAIN.
    if resume_action not in {
        "ALLOCATE_SUBDOMAIN",
        "BUY_DOMAIN",
    }:
        return

    operation_id_raw = str(
        payload.get("operation_id")
        or ""
    ).strip()

    if not operation_id_raw:
        raise ArgosControlJobError(
            "CITY_RESUME_OPERATION_ID_REQUIRED"
        )

    try:
        from uuid import UUID

        operation_id = UUID(
            operation_id_raw
        )
    except Exception as exc:
        raise ArgosControlJobError(
            "CITY_RESUME_OPERATION_ID_INVALID"
        ) from exc

    operation = db.get(
        ArgosOperation,
        operation_id,
    )

    if operation is None:
        raise ArgosControlJobError(
            "CITY_RESUME_OPERATION_NOT_FOUND"
        )

    expected_profile_ref = str(
        payload.get("profile_ref")
        or ""
    ).strip()

    if (
        expected_profile_ref
        and str(
            job.profile_ref
            or ""
        ).strip()
        != expected_profile_ref
    ):
        raise ArgosControlJobError(
            "CITY_RESUME_PROFILE_REF_MISMATCH"
        )

    # Import local evita criar acoplamento circular
    # entre control_jobs.py e services.py.
    from app.argos.services import (
        create_new_company_domain_job,
    )

    try:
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
            # ARGOS_V2_RESUME_TRANSACTION_OWNER
            # O callback externo controla o commit.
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
        # ARGOS_V2_BLOCKED_NO_BUY_DOMAIN
        elif resolve_domain_entry_mode_v2(operation) == 'BLOCKED':
            raise RuntimeError('V2_OPERATION_NOT_IN_PILOT_SCOPE')
        else:
            create_new_company_domain_job(
                db,
                operation=operation,
            )

    except RuntimeError as exc:
        detail = str(exc)

        # -------------------------------------------------------------
        # Idempotência:
        #
        # - já existe BUY_DOMAIN para a operação;
        # - ou domínio já foi concluído por tentativa anterior.
        #
        # Ambos significam que o resume já aconteceu.
        # -------------------------------------------------------------
        if detail in {
            "ACTION_ALREADY_PENDING",
            "DOMAIN_ALREADY_COMPLETE",
        }:
            return

        raise


def complete_control_job(
    db: Session,
    *,
    job: ArgosControlJob,
    worker_id: str,
    result: dict | None = None,
) -> ArgosControlJob:
    worker_id = str(
        worker_id or ""
    ).strip()

    if (
        job.worker_id
        and job.worker_id
        != worker_id
    ):
        raise ArgosControlJobError(
            "CONTROL_JOB_WORKER_MISMATCH"
        )

    if job.status == "succeeded":
        _resume_operation_after_adspower_import(
            db,
            job=job,
        )
        return job

    if job.status != "running":
        raise ArgosControlJobError(
            "CONTROL_JOB_NOT_RUNNING"
        )

    job.status = "succeeded"
    job.result = dict(
        result or {}
    )
    job.error = None
    job.finished_at = datetime.now(
        timezone.utc
    )

    db.commit()
    db.refresh(
        job
    )

    _resume_operation_after_adspower_import(
        db,
        job=job,
    )

    return job


def fail_control_job(
    db: Session,
    *,
    job: ArgosControlJob,
    worker_id: str,
    error: str,
) -> ArgosControlJob:
    worker_id = str(
        worker_id or ""
    ).strip()

    if (
        job.worker_id
        and job.worker_id
        != worker_id
    ):
        raise ArgosControlJobError(
            "CONTROL_JOB_WORKER_MISMATCH"
        )

    if job.status == "failed":
        return job

    if job.status != "running":
        raise ArgosControlJobError(
            "CONTROL_JOB_NOT_RUNNING"
        )

    job.status = "failed"
    job.error = str(
        error or "UNKNOWN_ERROR"
    )[:5000]

    job.finished_at = datetime.now(
        timezone.utc
    )

    db.commit()
    db.refresh(
        job
    )

    return job
