from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import (
    BaseModel,
    Field,
)


class ArgosMetaProfileControlResponse(
    BaseModel
):
    id: UUID

    label: str
    display_name: str | None
    profile_ref: str

    facebook_id_suffix: str | None

    allocation_order: int
    status: str
    capacity: int
    active_assignments: int
    available_slots: int


class OpenMetaProfileRequest(
    BaseModel
):
    profile_ref: str = Field(
        min_length=5,
        max_length=180,
    )


class CompanyIntakeControlRequest(
    BaseModel
):
    batch_id: UUID


class ArgosControlJobResponse(
    BaseModel
):
    id: UUID

    action: str
    profile_ref: str | None
    status: str

    payload: dict
    result: dict | None

    error: str | None
    worker_id: str | None

    claimed_at: datetime | None
    finished_at: datetime | None

    created_at: datetime
    updated_at: datetime

    model_config = {
        "from_attributes": True,
    }


class ArgosControlWorkerClaimResponse(
    BaseModel
):
    job: ArgosControlJobResponse | None


class ArgosMetaProfileImportItemResponse(
    BaseModel
):
    id: UUID
    profile_ref: str
    label: str

    facebook_id_suffix: str | None

    allocation_order: int
    status: str
    capacity: int

    import_status: str
    totp_configured: bool


class ArgosMetaProfileImportResponse(
    BaseModel
):
    total: int
    created: int
    updated: int

    profiles: list[
        ArgosMetaProfileImportItemResponse
    ]


class ArgosWorkerCnpjBatchDownloadResponse(
    BaseModel
):
    batch_id: UUID
    file_name: str
    size_bytes: int
    download_url: str


class ArgosWorkerProfileResolveRequest(
    BaseModel
):
    profile_ref: str = Field(
        min_length=5,
        max_length=180,
    )


class ArgosWorkerProfileResolveResponse(
    BaseModel
):
    profile_ref: str
    label: str
    allocation_order: int

    facebook_id: str
    primary_email: str

    password: str
    totp_secret: str

    email_password: str

    recovery_email: str
    recovery_email_password: str

    two_factor_site: str
    auxiliary_token: str

class ArgosMetaProfileStatusRequest(BaseModel):
    status: str


class ArgosMetaProfileStatusResponse(BaseModel):
    id: UUID
    profile_ref: str
    status: str

class ArgosMetaProfileDisplayNameRequest(BaseModel):
    display_name: str | None = Field(
        default=None,
        max_length=180,
    )


class ArgosMetaProfileDisplayNameResponse(BaseModel):
    id: UUID
    profile_ref: str
    display_name: str | None
