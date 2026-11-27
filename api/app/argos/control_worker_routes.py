from __future__ import annotations

from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
)
from sqlalchemy.orm import Session

from app.argos.control_jobs import (
    ArgosControlJobError,
    claim_next_control_job,
    complete_control_job,
    fail_control_job,
)
from app.argos.control_schemas import (
    ArgosControlJobResponse,
    ArgosControlWorkerClaimResponse,
    ArgosWorkerCnpjBatchDownloadResponse,
    ArgosWorkerProfileResolveRequest,
    ArgosWorkerProfileResolveResponse,
)
from app.argos.profile_import import (
    ArgosProfileImportError,
    resolve_meta_profile_for_worker,
    resolve_meta_profile_for_adspower_import,
)

from app.argos.models import (
    ArgosCnpjBatch,
    ArgosControlJob,
)
from app.argos.schemas import (
    WorkerClaimRequest,
    WorkerCompleteRequest,
    WorkerFailRequest,
)
from app.argos.worker_routes import (
    require_worker_token,
)
from app.core.database import get_db
from app.downloads.storage import (
    generate_download_url,
)


router = APIRouter(
    prefix="/argos-control-worker",
    tags=["Argos Control Worker"],
)


@router.post(
    "/claim",
    response_model=(
        ArgosControlWorkerClaimResponse
    ),
    dependencies=[
        Depends(
            require_worker_token
        )
    ],
)
def claim_control_job(
    payload: WorkerClaimRequest,
    db: Session = Depends(get_db),
):
    try:
        job = claim_next_control_job(
            db,
            worker_id=payload.worker_id,
        )

    except ArgosControlJobError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc

    return (
        ArgosControlWorkerClaimResponse(
            job=job
        )
    )


@router.post(
    "/jobs/{job_id}/complete",
    response_model=ArgosControlJobResponse,
    dependencies=[
        Depends(
            require_worker_token
        )
    ],
)
def complete_control(
    job_id: UUID,
    payload: WorkerCompleteRequest,
    db: Session = Depends(get_db),
):
    job = db.get(
        ArgosControlJob,
        job_id,
    )

    if job is None:
        raise HTTPException(
            status_code=404,
            detail=(
                "Control job não encontrado."
            ),
        )

    try:
        return complete_control_job(
            db,
            job=job,
            worker_id=(
                payload.worker_id
            ),
            result=payload.result,
        )

    except ArgosControlJobError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc


@router.post(
    "/jobs/{job_id}/fail",
    response_model=ArgosControlJobResponse,
    dependencies=[
        Depends(
            require_worker_token
        )
    ],
)
def fail_control(
    job_id: UUID,
    payload: WorkerFailRequest,
    db: Session = Depends(get_db),
):
    job = db.get(
        ArgosControlJob,
        job_id,
    )

    if job is None:
        raise HTTPException(
            status_code=404,
            detail=(
                "Control job não encontrado."
            ),
        )

    try:
        return fail_control_job(
            db,
            job=job,
            worker_id=(
                payload.worker_id
            ),
            error=payload.error,
        )

    except ArgosControlJobError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc


@router.post(
    "/cnpj-batches/{batch_id}/download-url",
    response_model=(
        ArgosWorkerCnpjBatchDownloadResponse
    ),
    dependencies=[
        Depends(
            require_worker_token
        )
    ],
)
def create_cnpj_batch_download_url(
    batch_id: UUID,
    db: Session = Depends(get_db),
):
    batch = db.get(
        ArgosCnpjBatch,
        batch_id,
    )

    if batch is None:
        raise HTTPException(
            status_code=404,
            detail="CNPJ_BATCH_NOT_FOUND",
        )

    if batch.status != "parsed":
        raise HTTPException(
            status_code=409,
            detail="CNPJ_BATCH_NOT_ACTIVE",
        )

    object_key = str(
        batch.object_key
        or ""
    ).strip()

    if not object_key:
        raise HTTPException(
            status_code=409,
            detail="CNPJ_BATCH_OBJECT_MISSING",
        )

    return (
        ArgosWorkerCnpjBatchDownloadResponse(
            batch_id=batch.id,
            file_name=batch.original_filename,
            size_bytes=batch.size_bytes,
            download_url=generate_download_url(
                object_key,
                file_name=(
                    batch.original_filename
                ),
            ),
        )
    )


# =====================================================================
# ADSPOWER IMPORT MATERIAL
#
# Endpoint dedicado e protegido pelo worker token.
# O resolver normal /profiles/resolve permanece intocado.
# =====================================================================

@router.post(
    "/profiles/{profile_ref}/adspower-import",
    response_model=None,
    dependencies=[
        Depends(
            require_worker_token
        )
    ],
)
def resolve_worker_profile_for_adspower(
    profile_ref: str,
    db: Session = Depends(get_db),
):
    try:
        return (
            resolve_meta_profile_for_adspower_import(
                db,
                profile_ref=profile_ref,
            )
        )

    except ArgosProfileImportError as exc:
        detail = str(exc)

        raise HTTPException(
            status_code=(
                404
                if detail
                == "META_PROFILE_NOT_FOUND"
                else 409
            ),
            detail=detail,
        ) from exc


@router.post(
    "/profiles/resolve",
    response_model=ArgosWorkerProfileResolveResponse,
    dependencies=[
        Depends(
            require_worker_token
        )
    ],
)
def resolve_worker_profile(
    payload: ArgosWorkerProfileResolveRequest,
    db: Session = Depends(get_db),
):
    try:
        return resolve_meta_profile_for_worker(
            db,
            profile_ref=(
                payload.profile_ref
            ),
        )

    except ArgosProfileImportError as exc:
        detail = str(exc)

        raise HTTPException(
            status_code=(
                404
                if detail
                == "META_PROFILE_NOT_FOUND"
                else 409
            ),
            detail=detail,
        ) from exc



# =====================================================================
# ARGOS_PROXY_WORKER_ROUTES_V1
# Boundary protegido por worker token.
# Segredos do proxy só saem por esta rota.
# =====================================================================

@router.post(
    "/proxies/{proxy_id}/resolve",
    response_model=None,
    dependencies=[
        Depends(require_worker_token)
    ],
)
def resolve_argos_proxy(
    proxy_id: UUID,
    db: Session = Depends(get_db),
):
    from app.argos.proxy_pool import (
        ArgosProxyError,
        resolve_proxy_for_worker,
    )

    try:
        return resolve_proxy_for_worker(
            db,
            proxy_id=proxy_id,
        )
    except ArgosProxyError as exc:
        detail = str(exc)

        raise HTTPException(
            status_code=(
                404
                if detail == "PROXY_NOT_FOUND"
                else 409
            ),
            detail=detail,
        ) from exc


@router.post(
    "/proxies/{proxy_id}/assigned",
    response_model=None,
    dependencies=[
        Depends(require_worker_token)
    ],
)
def complete_argos_proxy_assignment(
    proxy_id: UUID,
    payload: dict,
    db: Session = Depends(get_db),
):
    from app.argos.proxy_pool import (
        ArgosProxyError,
        mark_proxy_assigned,
    )

    try:
        return mark_proxy_assigned(
            db,
            proxy_id=proxy_id,
            adspower_proxy_id=str(
                payload.get(
                    "adspower_proxy_id"
                )
                or ""
            ),
        )
    except ArgosProxyError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc


@router.post(
    "/proxies/{proxy_id}/failed",
    response_model=None,
    dependencies=[
        Depends(require_worker_token)
    ],
)
def fail_argos_proxy_assignment(
    proxy_id: UUID,
    payload: dict,
    db: Session = Depends(get_db),
):
    from app.argos.proxy_pool import (
        ArgosProxyError,
        mark_proxy_failed,
    )

    try:
        return mark_proxy_failed(
            db,
            proxy_id=proxy_id,
            error=str(
                payload.get("error")
                or "UNKNOWN_ERROR"
            ),
        )
    except ArgosProxyError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc



# =====================================================================
# ARGOS_PROXY_EMBEDDED_ROUTE_V1
#
# Confirma que o browser profile foi criado pelo AdsPower
# já contendo user_proxy_config no PRIMEIRO create.
# =====================================================================

@router.post(
    "/proxies/{proxy_id}/embedded",
    response_model=None,
    dependencies=[
        Depends(require_worker_token)
    ],
)
def complete_argos_embedded_proxy(
    proxy_id: UUID,
    db: Session = Depends(get_db),
):
    from app.argos.proxy_pool import (
        ArgosProxyError,
        mark_proxy_embedded,
    )

    try:
        return mark_proxy_embedded(
            db,
            proxy_id=proxy_id,
        )

    except ArgosProxyError as exc:
        detail = str(exc)

        raise HTTPException(
            status_code=(
                404
                if detail == "PROXY_NOT_FOUND"
                else 409
            ),
            detail=detail,
        ) from exc
