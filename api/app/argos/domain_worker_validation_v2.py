"""Server-side validation of Argos V2 domain jobs.

Read-only. Does not create jobs or authorize companies.
"""

from sqlalchemy import text

from app.argos.enterprise_authorization_v2 import (
    verify_enterprise_authorization_v2,
)


class DomainWorkerValidationError(RuntimeError):
    pass


def validate_domain_worker_job_v2(
    session,
    *,
    operation,
    job,
):
    if job.action != "ALLOCATE_SUBDOMAIN":
        raise DomainWorkerValidationError("V2_ACTION_INVALID")

    payload = job.payload

    if not isinstance(payload, dict):
        raise DomainWorkerValidationError("V2_PAYLOAD_INVALID")

    if payload.get("domain_v2") is not True:
        raise DomainWorkerValidationError("V2_MARKER_MISSING")

    if str(job.operation_id) != str(operation.id):
        raise DomainWorkerValidationError("V2_OPERATION_MISMATCH")

    # ARGOS_V2_PREFLIGHT_SELECTION_REVOCATION_GUARD
    from app.argos.domain_selection_repository_v2 import (
        resolve_persisted_domain_selection_v2,
    )

    selection = resolve_persisted_domain_selection_v2(
        session, operation
    )

    if selection != "V2":
        raise DomainWorkerValidationError(
            "V2_SELECTION_NOT_ACTIVE"
        )

    if not verify_enterprise_authorization_v2(
        session,
        operation=operation,
    ):
        raise DomainWorkerValidationError(
            "V2_ENTERPRISE_NOT_AUTHORIZED"
        )

    reservation = session.execute(
        text("""
            SELECT hostname, root_domain, slot
            FROM argos_domain_reservations_v2
            WHERE operation_id = :operation_id
        """),
        {"operation_id": operation.id},
    ).mappings().one_or_none()

    if reservation is None:
        raise DomainWorkerValidationError(
            "V2_RESERVATION_NOT_FOUND"
        )

    hostname = str(reservation["hostname"]).lower().rstrip(".")
    root = str(reservation["root_domain"]).lower().rstrip(".")
    # ARGOS_V2_DOMAIN_SLUG_VALIDATION
    from app.argos.domain_slug_v2 import normalize_domain_slug_v2

    client_slug = str(operation.client_slug)
    slug = normalize_domain_slug_v2(client_slug)
    slot = reservation["slot"]

    if root != "empresabra.com":
        raise DomainWorkerValidationError("V2_ROOT_INVALID")

    if hostname != f"{slug}.{root}":
        raise DomainWorkerValidationError("V2_HOSTNAME_INVALID")

    if not isinstance(slot, int) or not 1 <= slot <= 10:
        raise DomainWorkerValidationError("V2_SLOT_INVALID")

    if (
        payload.get("selected_domain") != hostname
        or payload.get("v2_root") != root
        or payload.get("v2_slot") != slot
        or payload.get("client_slug") != client_slug
        or payload.get("domain_slug") != slug
        or str(payload.get("operation_id")) != str(operation.id)
    ):
        raise DomainWorkerValidationError(
            "V2_PAYLOAD_RESERVATION_MISMATCH"
        )

    return {
        "operation_id": str(operation.id),
        "job_id": str(job.id),
        "hostname": hostname,
        "root": root,
        "slot": slot,
        "authorized": True,
    }
