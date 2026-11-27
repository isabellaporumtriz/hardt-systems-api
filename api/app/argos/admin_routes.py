from __future__ import annotations

from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    UploadFile,
    status,
)
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.argos.models import (
    ArgosCnpjBatch,
    ArgosCnpjBatchItem,
    ArgosIntake,
    ArgosJob,
    ArgosOperation,
)
from app.argos.schemas import (
    ArgosCnpjBatchCurrentResponse,
    ArgosCnpjBatchDetailResponse,
    ArgosCnpjBatchResponse,
    CnpjIntakeConfirmRequest,
    CnpjIntakeResponse,
    JobCreateRequest,
    JobResponse,
    FinalizeOperationRequest,
    LegacyReconciliationDecisionRequest,
    MetaVerificationTagRequest,
    MetaVerificationTagResponse,
    OperationCreateRequest,
    OperationResponse,
)
from app.argos.services import (
    create_job,
    create_operation,
    ensure_legacy_reconciliation,
)
from app.argos.documents import (
    ArgosDocumentError,
    create_operation_document,
)

from app.argos.finalization import (
    ArgosFinalizationError,
    PROFILE_COMPANY_FILENAME,
    generate_profile_company_sheet,
    finalize_operation,
)

from app.argos.intake import (
    ArgosIntakeError,
    create_cnpj_intake,
    confirm_cnpj_intake,
)
from app.argos.cnpj_batch import (
    create_cnpj_batch,
    get_cnpj_batch_items,
)
from app.argos.legacy import (
    decide_legacy_reconciliation,
)
from app.argos.meta_manual import (
    MetaManualError,
    publish_facebook_domain_verification,
    recheck_facebook_domain_verification,
)
from app.auth.dependencies import (
    get_current_admin,
)
from app.core.database import get_db
from app.users.models import User


router = APIRouter(
    prefix="/admin/argos",
    tags=["Admin Argos"],
)


@router.post(
    "/cnpj-batches",
    response_model=ArgosCnpjBatchResponse,
    status_code=status.HTTP_201_CREATED,
)
async def upload_cnpj_batch(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    admin: User = Depends(
        get_current_admin
    ),
):
    content = await file.read()

    try:
        return create_cnpj_batch(
            db,
            original_filename=(
                file.filename
                or "cnpjs.xlsx"
            ),
            mime_type=(
                file.content_type
                or (
                    "application/"
                    "vnd.openxmlformats-"
                    "officedocument."
                    "spreadsheetml.sheet"
                )
            ),
            content=content,
            created_by_user_id=(
                admin.id
            ),
        )

    except ArgosIntakeError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc


@router.get(
    "/cnpj-batches/current",
    response_model=ArgosCnpjBatchCurrentResponse,
)
def read_current_cnpj_batch(
    db: Session = Depends(get_db),
    _admin: User = Depends(
        get_current_admin
    ),
):
    batch = db.scalar(
        select(
            ArgosCnpjBatch
        )
        .where(
            ArgosCnpjBatch.status
            == "parsed"
        )
        .order_by(
            ArgosCnpjBatch
            .created_at
            .desc()
        )
        .limit(1)
    )

    if batch is None:
        raise HTTPException(
            status_code=404,
            detail=(
                "Nenhum lote de CNPJs "
                "ativo encontrado."
            ),
        )

    rows = db.execute(
        select(
            ArgosCnpjBatchItem.status,
            func.count(
                ArgosCnpjBatchItem.id
            ),
        )
        .where(
            ArgosCnpjBatchItem.batch_id
            == batch.id
        )
        .group_by(
            ArgosCnpjBatchItem.status
        )
    ).all()

    counts = {
        str(status_name): int(
            count or 0
        )
        for status_name, count
        in rows
    }

    return {
        "id": batch.id,
        "status": batch.status,
        "original_filename":
            batch.original_filename,
        "mime_type":
            batch.mime_type,
        "size_bytes":
            batch.size_bytes,
        "total_rows":
            batch.total_rows,
        "valid_count":
            batch.valid_count,
        "duplicate_count":
            batch.duplicate_count,
        "invalid_count":
            batch.invalid_count,
        "created_by_user_id":
            batch.created_by_user_id,
        "created_at":
            batch.created_at,
        "updated_at":
            batch.updated_at,

        "object_key":
            getattr(
                batch,
                "object_key",
                None,
            ),

        "pending_count":
            counts.get(
                "pending",
                0,
            ),

        "processing_count":
            counts.get(
                "processing",
                0,
            ),

        "completed_count":
            counts.get(
                "completed",
                0,
            ),

        "failed_count":
            counts.get(
                "failed",
                0,
            ),
    }


@router.get(
    "/cnpj-batches/{batch_id}",
    response_model=(
        ArgosCnpjBatchDetailResponse
    ),
)
def read_cnpj_batch(
    batch_id: UUID,
    db: Session = Depends(get_db),
    _admin: User = Depends(
        get_current_admin
    ),
):
    batch = db.get(
        ArgosCnpjBatch,
        batch_id,
    )

    if not batch:
        raise HTTPException(
            status_code=404,
            detail=(
                "Lote de CNPJs "
                "não encontrado."
            ),
        )

    items = get_cnpj_batch_items(
        db,
        batch_id=batch_id,
    )

    summary = (
        ArgosCnpjBatchResponse
        .model_validate(batch)
        .model_dump()
    )

    return ArgosCnpjBatchDetailResponse(
        **summary,
        items=items,
    )


@router.post(
    "/intakes/cnpj-card",
    response_model=CnpjIntakeResponse,
    status_code=status.HTTP_201_CREATED,
)
async def upload_cnpj_card(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    admin: User = Depends(
        get_current_admin
    ),
):
    content = await file.read()

    try:
        return create_cnpj_intake(
            db,
            original_filename=(
                file.filename
                or "cartao-cnpj.pdf"
            ),
            mime_type=(
                file.content_type
                or "application/pdf"
            ),
            content=content,
            created_by_user_id=(
                admin.id
            ),
        )

    except ArgosIntakeError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc


@router.get(
    "/intakes/{intake_id}",
    response_model=CnpjIntakeResponse,
)
def read_cnpj_intake(
    intake_id: UUID,
    db: Session = Depends(get_db),
    _admin: User = Depends(
        get_current_admin
    ),
):
    intake = db.get(
        ArgosIntake,
        intake_id,
    )

    if not intake:
        raise HTTPException(
            status_code=404,
            detail=(
                "Intake Argos "
                "não encontrado."
            ),
        )

    return intake


@router.post(
    "/intakes/{intake_id}/confirm",
    response_model=OperationResponse,
    status_code=status.HTTP_201_CREATED,
)
def confirm_cnpj_card(
    intake_id: UUID,
    payload: CnpjIntakeConfirmRequest,
    db: Session = Depends(get_db),
    admin: User = Depends(
        get_current_admin
    ),
):
    intake = db.get(
        ArgosIntake,
        intake_id,
    )

    if not intake:
        raise HTTPException(
            status_code=404,
            detail=(
                "Intake Argos "
                "não encontrado."
            ),
        )

    try:
        operation = confirm_cnpj_intake(
            db,
            intake=intake,
            company_data=(
                payload.company_data.model_dump()
            ),
            created_by_user_id=(
                admin.id
            ),
        )

        ensure_legacy_reconciliation(
            db,
            operation=operation,
        )

        db.refresh(
            operation
        )

        return operation

    except ArgosIntakeError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc


@router.post(
    "/operations/{operation_id}/legacy-reconciliation/decision",
    response_model=OperationResponse,
)
def decide_operation_legacy_reconciliation(
    operation_id: UUID,
    payload: LegacyReconciliationDecisionRequest,
    db: Session = Depends(get_db),
    _admin: User = Depends(
        get_current_admin
    ),
):
    operation = db.get(
        ArgosOperation,
        operation_id,
    )

    if not operation:
        raise HTTPException(
            status_code=404,
            detail=(
                "Operação Argos "
                "não encontrada."
            ),
        )

    try:
        decide_legacy_reconciliation(
            operation,
            decision=payload.decision,
        )

        db.commit()
        db.refresh(
            operation
        )

        return operation

    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        ) from exc

    except RuntimeError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc


@router.post(
    "/operations/{operation_id}/documents",
    response_model=CnpjIntakeResponse,
    status_code=status.HTTP_201_CREATED,
)
async def upload_operation_document(
    operation_id: UUID,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    admin: User = Depends(
        get_current_admin
    ),
):
    operation = db.get(
        ArgosOperation,
        operation_id,
    )

    if not operation:
        raise HTTPException(
            status_code=404,
            detail=(
                "Operação Argos "
                "não encontrada."
            ),
        )

    content = await file.read()

    try:
        return create_operation_document(
            db,
            operation=operation,
            original_filename=(
                file.filename
                or "documento.pdf"
            ),
            mime_type=(
                file.content_type
                or "application/pdf"
            ),
            content=content,
            created_by_user_id=(
                admin.id
            ),
        )

    except ArgosDocumentError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc


@router.get(
    "/operations/{operation_id}/documents",
    response_model=list[
        CnpjIntakeResponse
    ],
)
def list_operation_documents(
    operation_id: UUID,
    db: Session = Depends(get_db),
    _admin: User = Depends(
        get_current_admin
    ),
):
    operation = db.get(
        ArgosOperation,
        operation_id,
    )

    if not operation:
        raise HTTPException(
            status_code=404,
            detail=(
                "Operação Argos "
                "não encontrada."
            ),
        )

    return list(
        db.scalars(
            select(
                ArgosIntake
            )
            .where(
                ArgosIntake.operation_id
                == operation.id,
                ArgosIntake.document_type
                == "BUSINESS_DOCUMENT",
            )
            .order_by(
                ArgosIntake
                .created_at
                .desc()
            )
        ).all()
    )


@router.get(
    "/exports/profile-company.xlsx",
)
def download_profile_company_sheet(
    db: Session = Depends(get_db),
    _admin: User = Depends(
        get_current_admin
    ),
):
    content = generate_profile_company_sheet(
        db
    )

    return Response(
        content=content,
        media_type=(
            "application/"
            "vnd.openxmlformats-officedocument."
            "spreadsheetml.sheet"
        ),
        headers={
            "Content-Disposition": (
                "attachment; filename="
                + PROFILE_COMPANY_FILENAME
            ),
        },
    )


@router.post(
    "/operations/{operation_id}/finalize",
    response_model=OperationResponse,
)
def finalize_argos_operation(
    operation_id: UUID,
    payload: FinalizeOperationRequest | None = None,
    db: Session = Depends(get_db),
    _admin: User = Depends(
        get_current_admin
    ),
):
    operation = db.get(
        ArgosOperation,
        operation_id,
    )

    if not operation:
        raise HTTPException(
            status_code=404,
            detail=(
                "Operação Argos "
                "não encontrada."
            ),
        )

    try:
        return finalize_operation(
            db,
            operation=operation,
            business_id=(
                payload.business_id
                if payload is not None
                else None
            ),
            profile_login=(
                payload.profile_login
                if payload is not None
                else None
            ),
            message_capacity=(
                payload.message_capacity
                if payload is not None
                else None
            ),
        )

    except ArgosFinalizationError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc


@router.get(
    "/operations",
    response_model=list[
        OperationResponse
    ],
)
def list_operations(
    db: Session = Depends(get_db),
    _admin: User = Depends(
        get_current_admin
    ),
):
    return list(
        db.scalars(
            select(
                ArgosOperation
            ).where(ArgosOperation.status != "domain_only").order_by(
                ArgosOperation.created_at.desc()
            )
        )
    )


@router.post(
    "/operations",
    response_model=OperationResponse,
    status_code=status.HTTP_201_CREATED,
)
def new_operation(
    payload: OperationCreateRequest,
    db: Session = Depends(get_db),
    admin: User = Depends(
        get_current_admin
    ),
):
    try:
        return create_operation(
            db,
            company_name=(
                payload.company_name
            ),
            created_by_user_id=admin.id,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        ) from exc


@router.get(
    "/operations/{operation_id}",
    response_model=OperationResponse,
)
def read_operation(
    operation_id: UUID,
    db: Session = Depends(get_db),
    _admin: User = Depends(
        get_current_admin
    ),
):
    operation = db.get(
        ArgosOperation,
        operation_id,
    )

    if not operation:
        raise HTTPException(
            status_code=404,
            detail="Operação Argos não encontrada.",
        )

    return operation


@router.post(
    "/operations/{operation_id}/meta-verification-tag",
    response_model=MetaVerificationTagResponse,
)
def publish_operation_meta_verification_tag(
    operation_id: UUID,
    payload: MetaVerificationTagRequest,
    db: Session = Depends(get_db),
    _admin: User = Depends(
        get_current_admin
    ),
):
    operation = db.get(
        ArgosOperation,
        operation_id,
    )

    if not operation:
        raise HTTPException(
            status_code=404,
            detail="Operação Argos não encontrada.",
        )

    domain = str(
        operation.domain or ""
    ).strip().lower()

    site_url = str(
        operation.site_url or ""
    ).strip()

    if not domain:
        raise HTTPException(
            status_code=409,
            detail=(
                "META_MANUAL_DOMAIN_REQUIRED"
            ),
        )

    if not site_url:
        raise HTTPException(
            status_code=409,
            detail=(
                "META_MANUAL_LANDING_REQUIRED"
            ),
        )

    try:
        result = (
            publish_facebook_domain_verification(
                hostname=domain,
                site_url=site_url,
                operation_id=str(
                    operation.id
                ),
                meta_tag=payload.meta_tag,
            )
        )

    except MetaManualError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc

    company_data = dict(
        operation.company_data
        or {}
    )

    meta_manual = dict(
        company_data.get(
            "meta_manual"
        )
        or {}
    )

    meta_manual.update(
        {
            "domain_verification_published":
                bool(
                    result[
                        "published"
                    ]
                ),
            "domain_verification_public":
                bool(
                    result[
                        "publicly_verified"
                    ]
                ),
            "domain_verification_published_at":
                result[
                    "published_at"
                ],
        }
    )

    company_data[
        "meta_manual"
    ] = meta_manual

    operation.company_data = (
        company_data
    )

    operation.last_message = (
        "META_MANUAL_TAG_PUBLIC"
        if result[
            "publicly_verified"
        ]
        else (
            "META_MANUAL_TAG_PUBLISHED_"
            "PUBLIC_PENDING"
        )
    )

    db.commit()
    db.refresh(
        operation
    )

    return {
        "operation_id":
            operation.id,
        "domain":
            domain,
        "site_url":
            site_url,
        "published":
            result["published"],
        "publicly_verified":
            result[
                "publicly_verified"
            ],
        "replaced_existing":
            result[
                "replaced_existing"
            ],
        "published_at":
            result[
                "published_at"
            ],
    }




@router.post(
    "/operations/{operation_id}/meta-verification-tag/recheck",
    response_model=MetaVerificationTagResponse,
)
def recheck_operation_meta_verification_tag(
    operation_id: UUID,
    db: Session = Depends(get_db),
    _admin: User = Depends(
        get_current_admin
    ),
):
    operation = db.get(
        ArgosOperation,
        operation_id,
    )

    if not operation:
        raise HTTPException(
            status_code=404,
            detail="Operação Argos não encontrada.",
        )

    domain = str(
        operation.domain or ""
    ).strip().lower()

    site_url = str(
        operation.site_url or ""
    ).strip()

    if not domain:
        raise HTTPException(
            status_code=409,
            detail=(
                "META_MANUAL_DOMAIN_REQUIRED"
            ),
        )

    if not site_url:
        raise HTTPException(
            status_code=409,
            detail=(
                "META_MANUAL_LANDING_REQUIRED"
            ),
        )

    try:
        result = (
            recheck_facebook_domain_verification(
                hostname=domain,
                site_url=site_url,
            )
        )

    except MetaManualError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc

    company_data = dict(
        operation.company_data
        or {}
    )

    meta_manual = dict(
        company_data.get(
            "meta_manual"
        )
        or {}
    )

    published_at = str(
        meta_manual.get(
            "domain_verification_published_at"
        )
        or result["checked_at"]
    )

    meta_manual.update(
        {
            "domain_verification_published":
                True,
            "domain_verification_public":
                bool(
                    result[
                        "publicly_verified"
                    ]
                ),
            "domain_verification_checked_at":
                result[
                    "checked_at"
                ],
        }
    )

    company_data[
        "meta_manual"
    ] = meta_manual

    operation.company_data = (
        company_data
    )

    operation.last_message = (
        "META_MANUAL_TAG_PUBLIC"
        if result[
            "publicly_verified"
        ]
        else (
            "META_MANUAL_TAG_PUBLISHED_"
            "PUBLIC_PENDING"
        )
    )

    db.commit()
    db.refresh(
        operation
    )

    return {
        "operation_id":
            operation.id,
        "domain":
            domain,
        "site_url":
            site_url,
        "published":
            True,
        "publicly_verified":
            result[
                "publicly_verified"
            ],
        "replaced_existing":
            False,
        "published_at":
            published_at,
    }


@router.post(
    "/operations/{operation_id}/business/manual-confirm",
    response_model=OperationResponse,
)
def confirm_operation_business_manual(
    operation_id: UUID,
    payload: dict[str, str],
    db: Session = Depends(get_db),
    _admin: User = Depends(
        get_current_admin
    ),
):
    """
    Confirma um Business Portfolio criado
    manualmente pelo operador.

    NÃO cria Business Portfolio.
    NÃO executa navegador.
    NÃO altera worker.

    Apenas persiste o Business ID e libera
    o estado BUSINESS_CREATED.
    """

    operation = db.get(
        ArgosOperation,
        operation_id,
    )

    if operation is None:
        raise HTTPException(
            status_code=(
                status.HTTP_404_NOT_FOUND
            ),
            detail=(
                "ARGOS_OPERATION_NOT_FOUND"
            ),
        )

    business_id = str(
        payload.get(
            "business_id"
        )
        or ""
    ).strip()

    if (
        not business_id
        or not business_id.isdigit()
        or len(business_id) < 5
        or len(business_id) > 30
    ):
        raise HTTPException(
            status_code=(
                status.HTTP_422_UNPROCESSABLE_ENTITY
            ),
            detail=(
                "MANUAL_BUSINESS_ID_INVALID"
            ),
        )

    existing_business_id = str(
        operation.business_id
        or ""
    ).strip()

    completed_steps = {
        "BUSINESS_CREATED",
        "META_DOMAIN_VERIFIED",
        "DOMAIN_VERIFIED",
        "BUSINESS_INFO_COMPLETE",
        "BUSINESS_VERIFICATION_REVIEW",
        "BUSINESS_VERIFIED",
        "HARDT_ADMIN_ACCESS_PENDING",
        "HARDT_ADMIN_ACCESS_INVITED",
        "HARDT_ADMIN_ACCESS_COMPLETE",
    }

    # Idempotência:
    # se já salvamos o mesmo Business ID,
    # não fazemos absolutamente nada.
    if existing_business_id:
        if (
            existing_business_id
            != business_id
        ):
            raise HTTPException(
                status_code=(
                    status.HTTP_409_CONFLICT
                ),
                detail=(
                    "BUSINESS_ID_ALREADY_SET_DIFFERENT"
                ),
            )

        if (
            operation.current_step
            in completed_steps
        ):
            return operation

    if (
        operation.current_step
        != "META_LOGGED_IN"
    ):
        raise HTTPException(
            status_code=(
                status.HTTP_409_CONFLICT
            ),
            detail=(
                "META_LOGIN_REQUIRED_BEFORE_MANUAL_BUSINESS"
            ),
        )

    if not str(
        operation.domain
        or ""
    ).strip():
        raise HTTPException(
            status_code=(
                status.HTTP_409_CONFLICT
            ),
            detail=(
                "DOMAIN_REQUIRED_BEFORE_MANUAL_BUSINESS"
            ),
        )

    if not str(
        operation.site_url
        or ""
    ).strip():
        raise HTTPException(
            status_code=(
                status.HTTP_409_CONFLICT
            ),
            detail=(
                "LANDING_REQUIRED_BEFORE_MANUAL_BUSINESS"
            ),
        )

    # Nunca fazemos override enquanto o robô
    # ainda pode estar criando a BM.
    active_business_job = db.scalar(
        select(
            ArgosJob
        )
        .where(
            ArgosJob.operation_id
            == operation.id,
            ArgosJob.action
            == "CREATE_BUSINESS",
            ArgosJob.status.in_(
                (
                    "queued",
                    "running",
                )
            ),
        )
        .order_by(
            ArgosJob.created_at.desc()
        )
        .limit(1)
    )

    if active_business_job is not None:
        raise HTTPException(
            status_code=(
                status.HTTP_409_CONFLICT
            ),
            detail=(
                "CREATE_BUSINESS_STILL_ACTIVE"
            ),
        )

    operation.business_id = (
        business_id
    )

    operation.current_step = (
        "BUSINESS_CREATED"
    )

    operation.last_message = (
        "BUSINESS_CREATED_MANUAL"
    )

    db.commit()
    db.refresh(
        operation
    )

    return operation


@router.post(
    "/operations/{operation_id}/meta-domain/manual-confirm",
    response_model=OperationResponse,
)
def confirm_operation_meta_domain_manual(
    operation_id: UUID,
    db: Session = Depends(get_db),
    _admin: User = Depends(
        get_current_admin
    ),
):
    """
    Confirmação administrativa explícita.

    Usado somente após:
    1. meta tag publicada pelo Argos;
    2. tag confirmada publicamente;
    3. operador clicar em Verify na Meta.

    Não executa automação Meta.
    Não cria job.
    Não altera worker.
    """

    operation = db.get(
        ArgosOperation,
        operation_id,
    )

    if operation is None:
        raise HTTPException(
            status_code=(
                status.HTTP_404_NOT_FOUND
            ),
            detail=(
                "ARGOS_OPERATION_NOT_FOUND"
            ),
        )

    already_verified_steps = {
        "META_DOMAIN_VERIFIED",
        "DOMAIN_VERIFIED",
        "BUSINESS_INFO_COMPLETE",
        "BUSINESS_VERIFICATION_REVIEW",
        "BUSINESS_VERIFIED",
        "HARDT_ADMIN_ACCESS_PENDING",
        "HARDT_ADMIN_ACCESS_INVITED",
        "HARDT_ADMIN_ACCESS_COMPLETE",
    }

    if (
        operation.current_step
        in already_verified_steps
    ):
        return operation

    if not str(
        operation.domain
        or ""
    ).strip():
        raise HTTPException(
            status_code=(
                status.HTTP_409_CONFLICT
            ),
            detail=(
                "META_MANUAL_DOMAIN_REQUIRED"
            ),
        )

    if not str(
        operation.site_url
        or ""
    ).strip():
        raise HTTPException(
            status_code=(
                status.HTTP_409_CONFLICT
            ),
            detail=(
                "META_MANUAL_LANDING_REQUIRED"
            ),
        )

    if not str(
        operation.business_id
        or ""
    ).strip():
        raise HTTPException(
            status_code=(
                status.HTTP_409_CONFLICT
            ),
            detail=(
                "META_MANUAL_BUSINESS_ID_REQUIRED"
            ),
        )

    company_data = dict(
        operation.company_data
        or {}
    )

    meta_manual = dict(
        company_data.get(
            "meta_manual"
        )
        or {}
    )

    if (
        meta_manual.get(
            "domain_verification_public"
        )
        is not True
    ):
        raise HTTPException(
            status_code=(
                status.HTTP_409_CONFLICT
            ),
            detail=(
                "META_MANUAL_TAG_NOT_PUBLIC"
            ),
        )

    meta_manual[
        "domain_verified_in_meta_confirmed"
    ] = True

    company_data[
        "meta_manual"
    ] = meta_manual

    operation.company_data = (
        company_data
    )

    operation.current_step = (
        "META_DOMAIN_VERIFIED"
    )

    operation.last_message = (
        "META_DOMAIN_VERIFIED_MANUAL"
    )

    db.commit()
    db.refresh(
        operation
    )

    return operation



@router.get(
    "/operations/{operation_id}/jobs",
    response_model=list[JobResponse],
)
def list_operation_jobs(
    operation_id: UUID,
    db: Session = Depends(get_db),
    _admin: User = Depends(
        get_current_admin
    ),
):
    return list(
        db.scalars(
            select(
                ArgosJob
            )
            .where(
                ArgosJob.operation_id
                == operation_id
            )
            .order_by(
                ArgosJob.created_at.desc()
            )
        )
    )


@router.post(
    "/operations/{operation_id}/jobs",
    response_model=JobResponse,
    status_code=status.HTTP_201_CREATED,
)
def queue_operation_job(
    operation_id: UUID,
    payload: JobCreateRequest,
    db: Session = Depends(get_db),
    _admin: User = Depends(
        get_current_admin
    ),
):
    operation = db.get(
        ArgosOperation,
        operation_id,
    )

    if not operation:
        raise HTTPException(
            status_code=404,
            detail="Operação Argos não encontrada.",
        )

    try:
        return create_job(
            db,
            operation=operation,
            action=payload.action,
            selected_domain=(
                payload.selected_domain
            ),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        ) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc


# ============================================================
# BM ADMIN ROUTES — ISOLATED
# Administração de estoque de BMs.
# NÃO participa da confecção da BM.
# ============================================================

from uuid import UUID as _BmUUID

from fastapi import (
    Depends as _BmDepends,
    HTTPException as _BmHTTPException,
    Query as _BmQuery,
)
from sqlalchemy.orm import (
    Session as _BmSession,
)

from app.core.database import (
    get_db as _bm_get_db,
)
from app.argos.bm_admin import (
    ArgosBmAdminError as _ArgosBmAdminError,
    discard_bm as _discard_bm,
    list_bms as _list_bms,
    update_bm_message_capacity as _update_bm_message_capacity,
    verify_bm as _verify_bm,
)


@router.get(
    "/bms",
)
def list_argos_bms_admin(
    _admin: User = Depends(get_current_admin),
    status: str | None = _BmQuery(
        default=None,
    ),
    db: _BmSession = _BmDepends(
        _bm_get_db
    ),
):
    return _list_bms(
        db,
        status_filter=status,
    )


@router.patch(
    "/bms/{operation_id}/capacity",
    dependencies=[Depends(get_current_admin)],
)
def update_argos_bm_capacity_admin(
    operation_id: _BmUUID,
    payload: dict,
    db: _BmSession = _BmDepends(
        _bm_get_db
    ),
):
    try:
        result = (
            _update_bm_message_capacity(
                db,
                operation_id=operation_id,
                message_capacity=(
                    payload.get(
                        "message_capacity"
                    )
                ),
            )
        )

    except _ArgosBmAdminError as exc:
        code = str(exc)

        status_code = (
            404
            if code
            == "BM_OPERATION_NOT_FOUND"
            else 409
        )

        raise _BmHTTPException(
            status_code=status_code,
            detail=code,
        ) from exc

    return result


@router.post(
    "/bms/{operation_id}/discard",
    dependencies=[Depends(get_current_admin)],
)
def discard_argos_bm_admin(
    operation_id: _BmUUID,
    payload: dict,
    db: _BmSession = _BmDepends(
        _bm_get_db
    ),
):
    try:
        record = _discard_bm(
            db,
            operation_id=operation_id,
            reason=str(
                payload.get(
                    "reason"
                )
                or ""
            ),
        )
    except _ArgosBmAdminError as exc:
        code = str(exc)

        status_code = (
            404
            if code
            == "BM_OPERATION_NOT_FOUND"
            else 409
        )

        raise _BmHTTPException(
            status_code=status_code,
            detail=code,
        ) from exc

    return {
        "operation_id":
            str(record.operation_id),
        "status":
            record.status,
        "discard_reason":
            record.discard_reason,
        "discarded_at":
            record.discarded_at,
    }



@router.post(
    "/bms/{operation_id}/verify",
    dependencies=[Depends(get_current_admin)],
)
def verify_argos_bm_admin(
    operation_id: _BmUUID,
    db: _BmSession = _BmDepends(
        _bm_get_db
    ),
):
    try:
        record = _verify_bm(
            db,
            operation_id=operation_id,
        )

    except _ArgosBmAdminError as exc:
        code = str(exc)

        status_code = (
            404
            if code
            == "BM_OPERATION_NOT_FOUND"
            else 409
        )

        raise _BmHTTPException(
            status_code=status_code,
            detail=code,
        ) from exc

    return {
        "operation_id":
            str(record.operation_id),

        "status":
            "READY",

        "verified":
            True,

        "ready":
            True,
    }


# =====================================================================
# ARGOS_AUTO_COMPANY_DOMAIN_V1
#
# Cartão CNPJ confirmado
#   -> candidatos ligados à empresa
#   -> Cloudflare domain-check NÃO COBRÁVEL
#   -> escolhe standard <= US$15
#   -> reutiliza BUY_DOMAIN canônico
#
# NÃO registra domínio nesta rota.
# NÃO toca Landing / Mail Routing / Meta.
# =====================================================================

@router.post(
    "/operations/{operation_id}/auto-domain",
)
def auto_select_company_domain(
    operation_id: str,
    db=Depends(get_db),
    _admin=Depends(
        get_current_admin
    ),
):
    from app.argos.auto_domain import (
        create_auto_company_domain_job,
    )

    try:
        return (
            create_auto_company_domain_job(
                db,
                operation_id=operation_id,
            )
        )

    except LookupError as exc:
        raise HTTPException(
            status_code=404,
            detail=str(exc),
        ) from exc

    except (
        RuntimeError,
        ValueError,
    ) as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc
