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
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.argos.control_jobs import (
    ArgosControlJobError,
    create_company_intake_job,
    create_open_meta_profile_job,
    create_identify_meta_profile_name_job,
)
from app.argos.control_schemas import (
    ArgosControlJobResponse,
    CompanyIntakeControlRequest,
    ArgosMetaProfileControlResponse,
    OpenMetaProfileRequest,
    ArgosMetaProfileImportResponse,
    ArgosMetaProfileStatusRequest,
    ArgosMetaProfileStatusResponse,
    ArgosMetaProfileDisplayNameRequest,
    ArgosMetaProfileDisplayNameResponse,
)
from app.argos.meta_pool import count_active_assignments
from app.argos.profile_import import (
    ArgosProfileImportError,
    MAX_PROFILE_IMPORT_BYTES,
    import_meta_profiles_text,
)

from app.argos.models import (
    ArgosControlJob,
    ArgosMetaProfile,
)
from app.auth.dependencies import (
    get_current_admin,
)
from app.core.database import get_db
from app.users.models import User


router = APIRouter(
    prefix="/admin/argos/control",
    tags=["Admin Argos Control"],
)


ACTION_CHECK_BM_VERIFICATION_GROUP = (
    "CHECK_BM_VERIFICATION_GROUP"
)


@router.get(
    "/meta-profiles",
    response_model=list[
        ArgosMetaProfileControlResponse
    ],
)
def list_meta_profiles(
    db: Session = Depends(get_db),
    admin: User = Depends(
        get_current_admin
    ),
):
    _ = admin

    profiles = db.scalars(
        select(
            ArgosMetaProfile
        ).order_by(
            ArgosMetaProfile
            .allocation_order
            .asc()
        )
    ).all()

    result = []

    for profile in profiles:
        facebook_id = str(
            profile.facebook_id
            or ""
        ).strip()

        suffix = (
            facebook_id[-4:]
            if facebook_id
            else None
        )

        active_assignments = (
            count_active_assignments(
                db,
                meta_profile_id=profile.id,
            )
        )

        available_slots = (
            max(
                int(profile.capacity)
                - active_assignments,
                0,
            )
            if profile.status == "available"
            else 0
        )

        result.append(
            ArgosMetaProfileControlResponse(
                id=profile.id,
                label=profile.label,
                display_name=profile.display_name,
                profile_ref=(
                    profile.profile_ref
                ),
                facebook_id_suffix=suffix,
                allocation_order=(
                    profile.allocation_order
                ),
                status=profile.status,
                capacity=profile.capacity,
                active_assignments=active_assignments,
                available_slots=available_slots,
            )
        )

    return result


@router.patch(
    "/meta-profiles/{profile_id}/display-name",
    response_model=ArgosMetaProfileDisplayNameResponse,
)
def update_meta_profile_display_name(
    profile_id: UUID,
    payload: ArgosMetaProfileDisplayNameRequest,
    db: Session = Depends(get_db),
    admin: User = Depends(
        get_current_admin
    ),
):
    _ = admin

    profile = db.get(
        ArgosMetaProfile,
        profile_id,
    )

    if profile is None:
        raise HTTPException(
            status_code=404,
            detail="META_PROFILE_NOT_FOUND",
        )

    display_name = str(
        payload.display_name
        or ""
    ).strip()

    profile.display_name = (
        display_name
        or None
    )

    db.commit()
    db.refresh(profile)

    return ArgosMetaProfileDisplayNameResponse(
        id=profile.id,
        profile_ref=profile.profile_ref,
        display_name=profile.display_name,
    )


@router.patch(
    "/meta-profiles/{profile_id}/status",
    response_model=ArgosMetaProfileStatusResponse,
)
def update_meta_profile_status(
    profile_id: UUID,
    payload: ArgosMetaProfileStatusRequest,
    db: Session = Depends(get_db),
    admin: User = Depends(
        get_current_admin
    ),
):
    _ = admin

    allowed_statuses = {
        "available",
        "quarantined",
        "disabled",
        "retired",
    }

    requested_status = str(
        payload.status
        or ""
    ).strip().lower()

    if requested_status not in allowed_statuses:
        raise HTTPException(
            status_code=422,
            detail="META_PROFILE_STATUS_INVALID",
        )

    profile = db.get(
        ArgosMetaProfile,
        profile_id,
    )

    if profile is None:
        raise HTTPException(
            status_code=404,
            detail="META_PROFILE_NOT_FOUND",
        )

    profile.status = requested_status

    db.commit()
    db.refresh(profile)

    return ArgosMetaProfileStatusResponse(
        id=profile.id,
        profile_ref=profile.profile_ref,
        status=profile.status,
    )


@router.post(
    "/open-meta-profile",
    response_model=ArgosControlJobResponse,
)
def open_meta_profile(
    payload: OpenMetaProfileRequest,
    db: Session = Depends(get_db),
    admin: User = Depends(
        get_current_admin
    ),
):
    _ = admin

    try:
        return create_open_meta_profile_job(
            db,
            profile_ref=(
                payload.profile_ref
            ),
        )

    except ArgosControlJobError as exc:
        detail = str(exc)

        if detail == "META_PROFILE_NOT_FOUND":
            status_code = 404
        else:
            status_code = 409

        raise HTTPException(
            status_code=status_code,
            detail=detail,
        ) from exc


@router.post(
    "/identify-meta-profile-name",
    response_model=ArgosControlJobResponse,
)
def identify_meta_profile_name(
    payload: OpenMetaProfileRequest,
    db: Session = Depends(get_db),
    admin: User = Depends(
        get_current_admin
    ),
):
    _ = admin

    try:
        return (
            create_identify_meta_profile_name_job(
                db,
                profile_ref=(
                    payload.profile_ref
                ),
            )
        )

    except ArgosControlJobError as exc:
        detail = str(exc)

        if detail == "META_PROFILE_NOT_FOUND":
            status_code = 404
        else:
            status_code = 409

        raise HTTPException(
            status_code=status_code,
            detail=detail,
        ) from exc


@router.post(
    "/company-intake",
    response_model=ArgosControlJobResponse,
)
def company_intake(
    payload: CompanyIntakeControlRequest,
    db: Session = Depends(get_db),
    admin: User = Depends(
        get_current_admin
    ),
):
    _ = admin

    try:
        return create_company_intake_job(
            db,
            batch_id=payload.batch_id,
        )

    except ArgosControlJobError as exc:
        detail = str(exc)

        raise HTTPException(
            status_code=(
                404
                if detail
                == "CNPJ_BATCH_NOT_FOUND"
                else 409
            ),
            detail=detail,
        ) from exc



@router.post(
    "/bm-verification-group",
    response_model=ArgosControlJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def create_bm_verification_group_job(
    db: Session = Depends(get_db),
    admin: User = Depends(
        get_current_admin
    ),
):
    _ = admin

    active_job = db.scalar(
        select(
            ArgosControlJob
        )
        .where(
            ArgosControlJob.action
            == ACTION_CHECK_BM_VERIFICATION_GROUP,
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

    if active_job is not None:
        return active_job

    job = ArgosControlJob(
        action=(
            ACTION_CHECK_BM_VERIFICATION_GROUP
        ),
        profile_ref=None,
        status="queued",
        payload={
            "group_name":
                "⏳ EM VERIFICACAO",
        },
    )

    db.add(job)
    db.commit()
    db.refresh(job)

    return job


@router.get(
    "/jobs/{job_id}",
    response_model=ArgosControlJobResponse,
)
def get_control_job(
    job_id: UUID,
    db: Session = Depends(get_db),
    admin: User = Depends(
        get_current_admin
    ),
):
    _ = admin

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

    return job


@router.post(
    "/import-meta-profiles",
    response_model=ArgosMetaProfileImportResponse,
    status_code=status.HTTP_201_CREATED,
)
async def import_meta_profiles(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    admin: User = Depends(
        get_current_admin
    ),
):
    _ = admin

    filename = str(
        file.filename
        or ""
    ).strip()

    if (
        not filename
        or not filename.lower()
        .endswith(".txt")
    ):
        raise HTTPException(
            status_code=422,
            detail="PROFILE_IMPORT_TXT_REQUIRED",
        )

    content = await file.read()

    if not content:
        raise HTTPException(
            status_code=422,
            detail="PROFILE_IMPORT_EMPTY",
        )

    if (
        len(content)
        > MAX_PROFILE_IMPORT_BYTES
    ):
        raise HTTPException(
            status_code=413,
            detail="PROFILE_IMPORT_TOO_LARGE",
        )

    try:
        text = content.decode(
            "utf-8-sig"
        )

    except UnicodeDecodeError as exc:
        raise HTTPException(
            status_code=422,
            detail="PROFILE_IMPORT_UTF8_REQUIRED",
        ) from exc

    try:
        result = import_meta_profiles_text(
            db,
            text=text,
        )

        # =====================================================
        # =====================================================
        # ARGOS_CITY_PROXY_DEFERRED_IMPORT_V1
        #
        # NOVA REGRA:
        #
        # O import administrativo cadastra somente o
        # ArgosMetaProfile no estoque lógico.
        #
        # NÃO:
        # - reserva proxy genérico;
        # - cria browser profile no AdsPower;
        # - abre Meta.
        #
        # O IMPORT_ADSPOWER_PROFILE será criado somente
        # quando a PRIMEIRA empresa daquele perfil informar
        # cidade/UF e seu proxy IPRoyal city-level já estiver
        # comprado e persistido.
        #
        # Assim o perfil novo permanece:
        #
        #   available
        #   0/2
        #   sem proxy
        #
        # até receber sua primeira empresa.
        # =====================================================
        db.commit()

        # O contrato do front permanece
        # TOTAL / CREATED / UPDATED / PROFILES.
        return result

    except ArgosProfileImportError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc



# =====================================================================
# ARGOS_PROXY_ADMIN_ROUTES_V1
# Administração do pool de proxies.
# Nenhuma credencial é devolvida ao front.
# =====================================================================

@router.get(
    "/proxies",
    response_model=None,
)
def list_argos_proxies(
    db: Session = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    _ = admin

    from app.argos.proxy_pool import (
        list_proxies,
    )

    return list_proxies(db)


@router.post(
    "/proxies/import",
    response_model=None,
    status_code=status.HTTP_201_CREATED,
)
async def import_argos_proxies(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    _ = admin

    from app.argos.proxy_pool import (
        ArgosProxyError,
        MAX_PROXY_IMPORT_BYTES,
        import_proxies_text,
    )

    filename = str(
        file.filename or ""
    ).strip()

    if not filename.lower().endswith(".txt"):
        raise HTTPException(
            status_code=422,
            detail="PROXY_IMPORT_TXT_REQUIRED",
        )

    raw = await file.read(
        MAX_PROXY_IMPORT_BYTES + 1
    )

    if len(raw) > MAX_PROXY_IMPORT_BYTES:
        raise HTTPException(
            status_code=413,
            detail="PROXY_IMPORT_TOO_LARGE",
        )

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HTTPException(
            status_code=422,
            detail="PROXY_IMPORT_UTF8_REQUIRED",
        ) from exc

    try:
        return import_proxies_text(
            db,
            text=text,
        )
    except ArgosProxyError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc


@router.post(
    "/proxies/{proxy_id}/assign/{profile_ref}",
    response_model=ArgosControlJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def assign_argos_proxy(
    proxy_id: UUID,
    profile_ref: str,
    db: Session = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    _ = admin

    from app.argos.proxy_pool import (
        ArgosProxyError,
        create_assign_proxy_job,
    )

    try:
        return create_assign_proxy_job(
            db,
            proxy_id=proxy_id,
            profile_ref=profile_ref,
        )
    except ArgosProxyError as exc:
        detail = str(exc)

        status_code = (
            404
            if detail in {
                "PROXY_NOT_FOUND",
                "META_PROFILE_NOT_FOUND",
            }
            else 409
        )

        raise HTTPException(
            status_code=status_code,
            detail=detail,
        ) from exc
