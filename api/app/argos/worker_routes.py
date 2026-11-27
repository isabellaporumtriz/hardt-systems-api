from __future__ import annotations

import secrets
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
)
from sqlalchemy.orm import Session

from app.argos.models import (
    ArgosJob,
    ArgosOperation,
)
from app.argos.schemas import (
    JobResponse,
    WorkerClaimRequest,
    WorkerClaimResponse,
    WorkerCompleteRequest,
    WorkerFailRequest,
)
from app.argos.services import (
    claim_next_job,
    complete_job,
    fail_job,
)
from app.argos.services import (
    ACTION_CREATE_LANDING_PAGE,
)
from app.argos.sites_schemas import (
    ArgosSiteUploadEntry,
    ArgosSiteUploadManifestRequest,
    ArgosSiteUploadManifestResponse,
)
from app.argos.sites_storage import (
    ArgosSitesStorageError,
    generate_site_upload_url,
    normalize_site_path,
)
from app.core.config import settings
from app.core.database import get_db


router = APIRouter(
    prefix="/argos-worker",
    tags=["Argos Worker"],
)


def require_worker_token(
    x_argos_worker_token: str | None = Header(
        default=None,
        alias="X-Argos-Worker-Token",
    ),
) -> None:
    expected = str(
        settings.argos_worker_token
        or ""
    )

    if not expected:
        raise HTTPException(
            status_code=503,
            detail="Argos worker não configurado.",
        )

    supplied = str(
        x_argos_worker_token
        or ""
    )

    if not secrets.compare_digest(
        expected,
        supplied,
    ):
        raise HTTPException(
            status_code=401,
            detail="Worker token inválido.",
        )


@router.post(
    "/claim",
    response_model=WorkerClaimResponse,
    dependencies=[
        Depends(
            require_worker_token
        )
    ],
)
def claim(
    payload: WorkerClaimRequest,
    db: Session = Depends(get_db),
):
    job = claim_next_job(
        db,
        worker_id=payload.worker_id,
    )

    return WorkerClaimResponse(
        job=job,
    )


@router.post(
    "/jobs/{job_id}/complete",
    response_model=JobResponse,
    dependencies=[
        Depends(
            require_worker_token
        )
    ],
)
def complete(
    job_id: UUID,
    payload: WorkerCompleteRequest,
    db: Session = Depends(get_db),
):
    job = db.get(
        ArgosJob,
        job_id,
    )

    if not job:
        raise HTTPException(
            status_code=404,
            detail="Job não encontrado.",
        )

    try:
        return complete_job(
            db,
            job=job,
            worker_id=(
                payload.worker_id
            ),
            result=payload.result,
        )
    except RuntimeError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc


@router.post(
    "/jobs/{job_id}/fail",
    response_model=JobResponse,
    dependencies=[
        Depends(
            require_worker_token
        )
    ],
)
def fail(
    job_id: UUID,
    payload: WorkerFailRequest,
    db: Session = Depends(get_db),
):
    job = db.get(
        ArgosJob,
        job_id,
    )

    if not job:
        raise HTTPException(
            status_code=404,
            detail="Job não encontrado.",
        )

    try:
        return fail_job(
            db,
            job=job,
            worker_id=(
                payload.worker_id
            ),
            error=payload.error,
        )
    except RuntimeError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc





# ============================================================
# ARGOS — META_DOMAIN / R2 INDEX ADAPTER
#
# Isolado do CREATE_LANDING_PAGE.
#
# Usado somente depois que a Meta fornece a
# facebook-domain-verification meta-tag.
#
# Permite sobrescrever exclusivamente:
#   index.html
#
# Não cria LP.
# Não cria domínio.
# Não altera Cloudflare Pages.
# Não usa Wrangler.
# ============================================================


def _running_meta_domain_job_for_business(
    *,
    db: Session,
    business_id: str,
):
    from sqlalchemy import select

    from app.argos.services import (
        ACTION_META_DOMAIN,
    )

    business_id = str(
        business_id or ""
    ).strip()

    if not business_id:
        raise HTTPException(
            status_code=400,
            detail="BUSINESS_ID_REQUIRED",
        )

    operation = db.scalar(
        select(
            ArgosOperation
        )
        .where(
            ArgosOperation.business_id
            == business_id
        )
        .order_by(
            ArgosOperation.created_at.desc()
        )
        .limit(1)
    )

    if operation is None:
        raise HTTPException(
            status_code=404,
            detail=(
                "META_DOMAIN_OPERATION_NOT_FOUND"
            ),
        )

    job = db.scalar(
        select(
            ArgosJob
        )
        .where(
            ArgosJob.operation_id
            == operation.id,
            ArgosJob.action
            == ACTION_META_DOMAIN,
            ArgosJob.status
            == "running",
        )
        .order_by(
            ArgosJob.claimed_at.desc()
        )
        .limit(1)
    )

    if job is None:
        raise HTTPException(
            status_code=409,
            detail="META_DOMAIN_JOB_NOT_RUNNING",
        )

    return operation, job


@router.post(
    (
        "/meta-domain/{business_id}"
        "/sites/index-upload-manifest"
    ),
    response_model=(
        ArgosSiteUploadManifestResponse
    ),
    dependencies=[
        Depends(
            require_worker_token
        )
    ],
)
def create_meta_domain_index_upload_manifest(
    business_id: str,
    payload: ArgosSiteUploadManifestRequest,
    db: Session = Depends(get_db),
):
    operation, job = (
        _running_meta_domain_job_for_business(
            db=db,
            business_id=business_id,
        )
    )

    expected_worker_id = str(
        job.worker_id or ""
    ).strip()

    supplied_worker_id = str(
        payload.worker_id or ""
    ).strip()

    if (
        not expected_worker_id
        or supplied_worker_id
        != expected_worker_id
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                "META_DOMAIN_SITE_WORKER_MISMATCH"
            ),
        )

    if len(payload.files) != 1:
        raise HTTPException(
            status_code=400,
            detail=(
                "META_DOMAIN_INDEX_ONLY_REQUIRED"
            ),
        )

    item = payload.files[0]

    try:
        relative_path = (
            normalize_site_path(
                item.path
            )
        )
    except ArgosSitesStorageError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        ) from exc

    if relative_path != "index.html":
        raise HTTPException(
            status_code=400,
            detail=(
                "META_DOMAIN_INDEX_ONLY_REQUIRED"
            ),
        )

    content_type = str(
        item.content_type or ""
    ).strip().lower()

    if not content_type.startswith(
        "text/html"
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "META_DOMAIN_INDEX_CONTENT_TYPE_INVALID"
            ),
        )

    hostname = str(
        operation.domain or ""
    ).strip().lower().rstrip(".")

    if not hostname:
        raise HTTPException(
            status_code=409,
            detail="SITE_UPLOAD_DOMAIN_REQUIRED",
        )

    try:
        (
            object_key,
            put_url,
        ) = generate_site_upload_url(
            hostname=hostname,
            relative_path="index.html",
            content_type="text/html",
            job_id=str(
                job.id
            ),
            operation_id=str(
                operation.id
            ),
        )

    except ArgosSitesStorageError as exc:
        detail = str(exc)

        raise HTTPException(
            status_code=(
                503
                if detail.startswith(
                    "ARGOS_SITES_R2_NOT_CONFIGURED"
                )
                else 400
            ),
            detail=detail,
        ) from exc

    return ArgosSiteUploadManifestResponse(
        hostname=hostname,
        expires_in_seconds=(
            settings
            .argos_sites_r2_presigned_expire_seconds
        ),
        uploads=[
            ArgosSiteUploadEntry(
                path="index.html",
                object_key=object_key,
                put_url=put_url,
                headers={
                    "Content-Type":
                        "text/html",
                    "Cache-Control":
                        "public, max-age=60",
                    "x-amz-meta-argos-job-id":
                        str(
                            job.id
                        ),
                    "x-amz-meta-argos-operation-id":
                        str(
                            operation.id
                        ),
                },
            )
        ],
    )


@router.post(
    (
        "/meta-domain/{business_id}"
        "/sites/index-upload-verify"
    ),
    dependencies=[
        Depends(
            require_worker_token
        )
    ],
)
def verify_meta_domain_index_upload(
    business_id: str,
    payload: dict,
    db: Session = Depends(get_db),
):
    from app.argos.sites_storage import (
        verify_site_index_upload,
    )

    operation, job = (
        _running_meta_domain_job_for_business(
            db=db,
            business_id=business_id,
        )
    )

    expected_worker_id = str(
        job.worker_id or ""
    ).strip()

    supplied_worker_id = str(
        payload.get(
            "worker_id"
        )
        or ""
    ).strip()

    if (
        not expected_worker_id
        or supplied_worker_id
        != expected_worker_id
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                "META_DOMAIN_SITE_WORKER_MISMATCH"
            ),
        )

    hostname = str(
        operation.domain or ""
    ).strip().lower().rstrip(".")

    try:
        result = (
            verify_site_index_upload(
                hostname=hostname,
                job_id=str(
                    job.id
                ),
                operation_id=str(
                    operation.id
                ),
            )
        )

    except ArgosSitesStorageError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc

    return {
        "verified":
            result.get(
                "verified"
            )
            is True,
        "hostname":
            hostname,
        "object_key":
            result.get(
                "object_key"
            ),
        "content_length":
            result.get(
                "content_length"
            ),
        "content_type":
            result.get(
                "content_type"
            ),
    }


@router.post(
    "/jobs/{job_id}/sites/upload-manifest",
    response_model=(
        ArgosSiteUploadManifestResponse
    ),
    dependencies=[
        Depends(
            require_worker_token
        )
    ],
)
def create_site_upload_manifest(
    job_id: UUID,
    payload: ArgosSiteUploadManifestRequest,
    db: Session = Depends(get_db),
):
    job = db.get(
        ArgosJob,
        job_id,
    )

    if job is None:
        raise HTTPException(
            status_code=404,
            detail="Job não encontrado.",
        )

    if (
        job.action
        != ACTION_CREATE_LANDING_PAGE
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                "SITE_UPLOAD_JOB_ACTION_INVALID"
            ),
        )

    if job.status != "running":
        raise HTTPException(
            status_code=409,
            detail="SITE_UPLOAD_JOB_NOT_RUNNING",
        )

    expected_worker_id = str(
        job.worker_id or ""
    ).strip()

    supplied_worker_id = str(
        payload.worker_id or ""
    ).strip()

    if (
        not expected_worker_id
        or supplied_worker_id
        != expected_worker_id
    ):
        raise HTTPException(
            status_code=409,
            detail="SITE_UPLOAD_WORKER_MISMATCH",
        )

    operation = db.get(
        ArgosOperation,
        job.operation_id,
    )

    if operation is None:
        raise HTTPException(
            status_code=404,
            detail="Operação Argos não encontrada.",
        )

    hostname = str(
        operation.domain or ""
    ).strip().lower().rstrip(".")

    if not hostname:
        raise HTTPException(
            status_code=409,
            detail="SITE_UPLOAD_DOMAIN_REQUIRED",
        )

    total_size = sum(
        item.size_bytes
        for item in payload.files
    )

    if total_size > 100 * 1024 * 1024:
        raise HTTPException(
            status_code=413,
            detail="SITE_UPLOAD_TOTAL_TOO_LARGE",
        )

    normalized_files = []
    seen_paths = set()

    try:
        for item in payload.files:
            relative_path = (
                normalize_site_path(
                    item.path
                )
            )

            if relative_path in seen_paths:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "SITE_UPLOAD_DUPLICATE_PATH: "
                        + relative_path
                    ),
                )

            seen_paths.add(
                relative_path
            )

            normalized_files.append(
                (
                    relative_path,
                    item.content_type.strip(),
                )
            )

    except ArgosSitesStorageError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        ) from exc

    if "index.html" not in seen_paths:
        raise HTTPException(
            status_code=400,
            detail=(
                "SITE_UPLOAD_INDEX_REQUIRED"
            ),
        )

    uploads = []

    try:
        for (
            relative_path,
            content_type,
        ) in normalized_files:

            cache_control = (
                "public, max-age=60"
                if relative_path.lower()
                .endswith(".html")
                else "public, max-age=86400"
            )

            (
                object_key,
                put_url,
            ) = generate_site_upload_url(
                hostname=hostname,
                relative_path=relative_path,
                content_type=content_type,
                job_id=str(
                    job.id
                ),
                operation_id=str(
                    operation.id
                ),
            )

            uploads.append(
                ArgosSiteUploadEntry(
                    path=relative_path,
                    object_key=object_key,
                    put_url=put_url,
                    headers={
                        "Content-Type":
                            content_type,
                        "Cache-Control":
                            cache_control,
                        "x-amz-meta-argos-job-id":
                            str(
                                job.id
                            ),
                        "x-amz-meta-argos-operation-id":
                            str(
                                operation.id
                            ),
                    },
                )
            )

    except ArgosSitesStorageError as exc:
        detail = str(exc)

        status_code = (
            503
            if detail.startswith(
                "ARGOS_SITES_R2_NOT_CONFIGURED"
            )
            else 400
        )

        raise HTTPException(
            status_code=status_code,
            detail=detail,
        ) from exc

    return (
        ArgosSiteUploadManifestResponse(
            hostname=hostname,
            expires_in_seconds=(
                settings
                .argos_sites_r2_presigned_expire_seconds
            ),
            uploads=uploads,
        )
    )


# ARGOS_V2_WORKER_PREEXECUTION_GATE
@router.get(
    "/v2/domain-preflight/{job_id}",
    dependencies=[Depends(require_worker_token)],
)
def validate_v2_domain_preflight(
    job_id: UUID,
    worker_id: str,
    db: Session = Depends(get_db),
):
    from fastapi import HTTPException
    from sqlalchemy import select

    from app.argos.models import ArgosJob, ArgosOperation
    from app.argos.domain_worker_validation_v2 import (
        validate_domain_worker_job_v2,
        DomainWorkerValidationError,
    )

    if not worker_id.strip():
        raise HTTPException(
            status_code=400,
            detail="V2_WORKER_ID_REQUIRED",
        )

    job = db.get(ArgosJob, job_id)

    if job is None:
        raise HTTPException(
            status_code=404,
            detail="V2_JOB_NOT_FOUND",
        )

    if job.status != "running":
        raise HTTPException(
            status_code=409,
            detail="V2_JOB_NOT_RUNNING",
        )

    if not job.worker_id or job.worker_id != worker_id:
        raise HTTPException(
            status_code=403,
            detail="V2_WORKER_MISMATCH",
        )

    operation = db.get(
        ArgosOperation,
        job.operation_id,
    )

    if operation is None:
        raise HTTPException(
            status_code=404,
            detail="V2_OPERATION_NOT_FOUND",
        )

    try:
        return validate_domain_worker_job_v2(
            db,
            operation=operation,
            job=job,
        )
    except DomainWorkerValidationError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc


# ARGOS_AUTHORIZED_CLAIM_BRIDGE_V1
@router.post(
    "/claim-authorized",
    response_model=WorkerClaimResponse,
    dependencies=[Depends(require_worker_token)],
)
def claim_authorized(payload: WorkerClaimRequest, db: Session = Depends(get_db)):
    from app.argos.authorized_worker_bridge import claim_next_authorized_job
    return WorkerClaimResponse(job=claim_next_authorized_job(db, worker_id=payload.worker_id))
