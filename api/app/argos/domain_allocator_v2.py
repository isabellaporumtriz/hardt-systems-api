"""Argos V2 domain allocation orchestration.

Disabled by default. No integration with production jobs.
"""

from app.argos.domain_inventory_filter_v2 import (
    collect_inventory,
)
from app.argos.domain_reservations_v2 import (
    ReservationV2Error,
    reserve_subdomain,
    validate_snapshot,
)
from app.argos.domain_pool_v2 import (
    normalize_hostname,
    normalize_slug,
)


def prepare_domain_allocation(root, slug):
    """Read-only preparation; does not reserve or deploy."""
    root = normalize_hostname(root)
    slug = normalize_slug(slug)

    snapshot = collect_inventory(root)
    occupied = validate_snapshot(snapshot)
    hostname = f"{slug}.{root}"

    if hostname in occupied:
        raise ReservationV2Error(
            "HOSTNAME_ALREADY_OCCUPIED"
        )

    if len(occupied) >= 10:
        raise ReservationV2Error(
            "ROOT_CAPACITY_EXHAUSTED"
        )

    return {
        "root": root,
        "hostname": hostname,
        "occupied": len(occupied),
        "potential_capacity": max(0, 10 - len(occupied)),
        "snapshot": snapshot,
        "reserved": False,
    }


def allocate_domain_v2(
    *,
    session,
    operation_id,
    root,
    slug,
    enable_write=False,
):
    """Disabled unless explicitly enabled by a caller.

    A fresh Cloudflare inventory is required per invocation.
    The caller controls transaction commit and rollback.
    """
    if not enable_write:
        raise ReservationV2Error("WRITES_DISABLED")

    prepared = prepare_domain_allocation(root, slug)

    return reserve_subdomain(
        session=session,
        operation_id=operation_id,
        slug=slug,
        snapshot=prepared["snapshot"],
        enable_write=True,
    )
