"""ARGOS V2 — Transactional domain reservations.

Isolated module. No automatic integration or migration.
Caller owns the database transaction.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import text

from app.argos.domain_pool_v2 import (
    CAPACITY_PER_ROOT,
    normalize_hostname,
    normalize_slug,
)

ALLOWED_ROOTS = frozenset({
    "empresabra.com",
})

MAX_INVENTORY_AGE_SECONDS = 300


class ReservationV2Error(RuntimeError):
    pass


@dataclass(frozen=True)
class InventorySnapshot:
    root: str
    occupied: frozenset[str]
    checked_at: datetime
    dns_checked: bool
    pages_checked: bool


def validate_snapshot(snapshot: InventorySnapshot) -> set[str]:
    root = normalize_hostname(snapshot.root)

    if root not in ALLOWED_ROOTS:
        raise ReservationV2Error("ROOT_NOT_APPROVED")

    if not snapshot.dns_checked or not snapshot.pages_checked:
        raise ReservationV2Error("INVENTORY_INCOMPLETE")

    if snapshot.checked_at.tzinfo is None:
        raise ReservationV2Error("INVENTORY_TIMEZONE_REQUIRED")

    age = (
        datetime.now(timezone.utc) - snapshot.checked_at
    ).total_seconds()

    if age < 0 or age > MAX_INVENTORY_AGE_SECONDS:
        raise ReservationV2Error("INVENTORY_STALE")

    occupied = {
        normalize_hostname(host)
        for host in snapshot.occupied
    }

    for hostname in occupied:
        if not hostname.endswith("." + root):
            raise ReservationV2Error("INVENTORY_ROOT_MISMATCH")

    return occupied


def reserve_subdomain(
    *,
    session,
    operation_id: str,
    slug: str,
    snapshot: InventorySnapshot,
    enable_write: bool = False,
) -> dict:

    if not enable_write:
        raise ReservationV2Error("WRITES_DISABLED")

    try:
        op_id = UUID(str(operation_id))
    except (TypeError, ValueError) as exc:
        raise ReservationV2Error("INVALID_OPERATION_ID") from exc

    root = normalize_hostname(snapshot.root)
    slug = normalize_slug(slug)
    external = validate_snapshot(snapshot)

    if not session.in_transaction():
        raise ReservationV2Error("TRANSACTION_REQUIRED")

    # Serialized by approved root. Requires every writer
    # to use this same convention.
    session.execute(
        text("""
            SELECT pg_advisory_xact_lock(
                hashtextextended(:root, 726201)
            )
        """),
        {"root": root},
    )

    existing = session.execute(
        text("""
            SELECT root_domain, hostname, slot
            FROM argos_domain_reservations_v2
            WHERE operation_id = :op_id
        """),
        {"op_id": op_id},
    ).mappings().first()

    if existing:
        if existing["root_domain"] != root:
            raise ReservationV2Error(
                "OPERATION_ALREADY_RESERVED_OTHER_ROOT"
            )

        return {
            "root": existing["root_domain"],
            "hostname": existing["hostname"],
            "slot": existing["slot"],
            "reused": True,
        }

    historical = {
        normalize_hostname(value)
        for value in session.execute(
            text("""
                SELECT domain
                FROM argos_operations
                WHERE domain IS NOT NULL
                  AND lower(domain) LIKE :suffix
            """),
            {"suffix": "%." + root},
        ).scalars()
    }

    rows = session.execute(
        text("""
            SELECT hostname, slot
            FROM argos_domain_reservations_v2
            WHERE root_domain = :root
        """),
        {"root": root},
    ).mappings().all()

    registered = {
        normalize_hostname(row["hostname"])
        for row in rows
    }

    occupied = external | historical | registered

    if len(occupied) >= CAPACITY_PER_ROOT:
        raise ReservationV2Error("ROOT_CAPACITY_EXHAUSTED")

    hostname = f"{slug}.{root}"

    if hostname in occupied:
        raise ReservationV2Error("HOSTNAME_ALREADY_OCCUPIED")

    used_slots = {int(row["slot"]) for row in rows}

    # External and historical allocations consume capacity.
    # Slots already assigned remain permanently occupied.
    first_slot = len(external | historical) + 1

    available = [
        slot for slot in range(
            first_slot,
            CAPACITY_PER_ROOT + 1
        )
        if slot not in used_slots
    ]

    if not available:
        raise ReservationV2Error("ROOT_SLOTS_EXHAUSTED")

    slot = available[0]

    session.execute(
        text("""
            INSERT INTO argos_domain_reservations_v2 (
                id, operation_id, root_domain,
                hostname, slot, status
            )
            VALUES (
                :id, :op_id, :root,
                :hostname, :slot, 'reserved'
            )
        """),
        {
            "id": uuid4(),
            "op_id": op_id,
            "root": root,
            "hostname": hostname,
            "slot": slot,
        },
    )

    return {
        "root": root,
        "hostname": hostname,
        "slot": slot,
        "reused": False,
    }
