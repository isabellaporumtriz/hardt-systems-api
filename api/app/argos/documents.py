from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from app.argos.models import (
    ArgosIntake,
    ArgosOperation,
)
from app.downloads.storage import (
    delete_private_object,
    upload_private_object,
)


MAX_BUSINESS_DOCUMENT_BYTES = (
    10 * 1024 * 1024
)


ALLOWED_DOCUMENT_STEPS = {
    "BUSINESS_INFO_COMPLETE",
    "BUSINESS_VERIFICATION_REVIEW",
    "BUSINESS_VERIFIED",
    "HARDT_ADMIN_ACCESS_PENDING",
    "HARDT_ADMIN_ACCESS_INVITED",
    "HARDT_ADMIN_ACCESS_COMPLETE",
}


class ArgosDocumentError(
    RuntimeError
):
    pass


def create_operation_document(
    db: Session,
    *,
    operation: ArgosOperation,
    original_filename: str,
    mime_type: str,
    content: bytes,
    created_by_user_id: UUID | None,
) -> ArgosIntake:

    filename = str(
        original_filename
        or "documento.pdf"
    ).strip()

    if (
        operation.current_step
        not in ALLOWED_DOCUMENT_STEPS
    ):
        raise ArgosDocumentError(
            "BUSINESS_INFO_REQUIRED_BEFORE_DOCUMENT"
        )

    if not content:
        raise ArgosDocumentError(
            "DOCUMENT_FILE_EMPTY"
        )

    if (
        len(content)
        > MAX_BUSINESS_DOCUMENT_BYTES
    ):
        raise ArgosDocumentError(
            "DOCUMENT_FILE_TOO_LARGE"
        )

    if not content.startswith(
        b"%PDF"
    ):
        raise ArgosDocumentError(
            "DOCUMENT_FILE_NOT_PDF"
        )

    if not filename.lower().endswith(
        ".pdf"
    ):
        raise ArgosDocumentError(
            "DOCUMENT_FILE_MUST_BE_PDF"
        )

    document_id = uuid4()

    object_key = (
        "argos/operations/"
        f"{operation.id}/"
        "business-documents/"
        f"{document_id}/"
        "document.pdf"
    )

    uploaded = False

    try:
        upload_private_object(
            object_key,
            content=content,
            content_type="application/pdf",
        )

        uploaded = True

        now = datetime.now(
            timezone.utc
        )

        document = ArgosIntake(
            id=document_id,
            document_type=(
                "BUSINESS_DOCUMENT"
            ),
            status="attached",
            original_filename=filename,
            object_key=object_key,
            mime_type="application/pdf",
            size_bytes=len(content),
            extracted_text=None,
            extracted_data={
                "source":
                    "argos_front_manual_upload",
                "purpose":
                    "business_verification",
            },
            parse_error=None,
            operation_id=operation.id,
            confirmed_at=now,
            created_by_user_id=(
                created_by_user_id
            ),
        )

        db.add(document)

        operation.last_message = (
            "Documento empresarial "
            "anexado: "
            + filename
        )

        db.commit()
        db.refresh(document)

        return document

    except Exception:
        db.rollback()

        if uploaded:
            try:
                delete_private_object(
                    object_key
                )
            except Exception:
                pass

        raise
