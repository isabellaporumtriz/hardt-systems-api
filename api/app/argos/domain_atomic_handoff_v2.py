"""Atomic reservation and domain-job handoff for Argos V2.

Caller owns transaction and must commit or rollback.
Never buys domains or publishes websites.
"""

from sqlalchemy import select

from app.argos.models import ArgosJob
from app.argos.domain_handoff_v2 import prepare_v2_handoff
from app.argos.domain_reservations_v2 import ReservationV2Error
from app.argos.domain_slug_v2 import normalize_domain_slug_v2


def create_atomic_domain_handoff(
    *,
    session,
    operation,
    verified_authorization=False,
    enable_write=False,
):
    # ARGOS_V2_PERSISTED_ROUTING_ACTIVE
    from app.argos.domain_entry_policy_v2 import (
        resolve_persisted_domain_entry_mode_v2,
    )

    if resolve_persisted_domain_entry_mode_v2(
        session, operation
    ) != "V2":
        raise ReservationV2Error("V2_OPERATION_NOT_SELECTED")

    if not enable_write:
        raise ReservationV2Error("WRITES_DISABLED")

    if not verified_authorization:
        raise ReservationV2Error("OPERATION_NOT_AUTHORIZED")

    if not session.in_transaction():
        raise ReservationV2Error("TRANSACTION_REQUIRED")

    existing = session.scalar(
        select(ArgosJob)
        .where(
            ArgosJob.operation_id == operation.id,
            ArgosJob.action == "ALLOCATE_SUBDOMAIN",
        )
        .order_by(ArgosJob.created_at.desc())
        .limit(1)
    )

    if existing is not None:
        from sqlalchemy import text

        payload = existing.payload or {}

        if not isinstance(payload, dict) or payload.get("domain_v2") is not True:
            raise ReservationV2Error("LEGACY_JOB_REUSE_BLOCKED")

        reservation = session.execute(
            text("""
                SELECT root_domain, hostname, slot
                FROM argos_domain_reservations_v2
                WHERE operation_id = :operation_id
            """),
            {"operation_id": operation.id},
        ).mappings().one_or_none()

        if reservation is None:
            raise ReservationV2Error("V2_JOB_WITHOUT_RESERVATION")

        if (
            payload.get("selected_domain") != reservation["hostname"]
            or payload.get("v2_root") != reservation["root_domain"]
            or payload.get("v2_slot") != reservation["slot"]
            or reservation["root_domain"] != "empresabra.com"
            or payload.get("client_slug") != operation.client_slug
                or payload.get('domain_slug') != normalize_domain_slug_v2(operation.client_slug)
        ):
            raise ReservationV2Error("V2_JOB_RESERVATION_MISMATCH")

        if existing.status not in ("queued", "running", "succeeded"):
            raise ReservationV2Error("V2_EXISTING_JOB_NOT_REUSABLE")

        return {
            "job_id": str(existing.id),
            "hostname": reservation["hostname"],
            "slot": reservation["slot"],
            "reused": True,
            "created": False,
        }

    if str(operation.domain or "").strip():
        raise ReservationV2Error("OPERATION_ALREADY_HAS_DOMAIN")

    from sqlalchemy import text

    legacy_purchase = session.execute(
        text("""
            SELECT 1 FROM argos_jobs
            WHERE operation_id = :operation_id
              AND action = 'BUY_DOMAIN'
                  AND status IN ('queued', 'running', 'succeeded')
            LIMIT 1
        """),
        {"operation_id": operation.id},
    ).first()

    if legacy_purchase is not None:
        raise ReservationV2Error("EXISTING_BUY_DOMAIN_JOB")

    # ARGOS_V2_DOMAIN_SLUG_BRIDGE
    domain_slug = normalize_domain_slug_v2(operation.client_slug)

    handoff = prepare_v2_handoff(
        session=session,
        operation_id=operation.id,
        slug=domain_slug,
        authorized=True,
        enable_write=True,
    )

    hostname = handoff["hostname"]

    job = ArgosJob(
        operation_id=operation.id,
        action="ALLOCATE_SUBDOMAIN",
        status="queued",
        payload={
            "operation_id": str(operation.id),
            "company_name": operation.company_name,
            "client_slug": operation.client_slug,
            "domain_slug": domain_slug,
            "selected_domain": hostname,
            "domain_candidates": [hostname],
            "domain_v2": True,
            "v2_root": handoff["root"],
            "v2_slot": handoff["slot"],
        },
    )

    session.add(job)
    session.flush()

    operation.last_message = (
        "ARGOS V2: subdominio reservado e job enfileirado."
    )

    return {
        "job_id": str(job.id),
        "hostname": hostname,
        "slot": handoff["slot"],
        "reused": False,
        "created": True,
    }
