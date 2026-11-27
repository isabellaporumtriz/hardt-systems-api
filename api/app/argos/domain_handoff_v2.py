"""Isolated Argos V2 domain handoff.

Does not enqueue jobs, publish websites or purchase domains.
A caller must own the transaction and authorize the operation.
"""

from app.argos.domain_allocator_v2 import allocate_domain_v2
from app.argos.domain_reservations_v2 import ReservationV2Error

PILOT_ROOT = "empresabra.com"


def prepare_v2_handoff(
    *,
    session,
    operation_id,
    slug,
    authorized=False,
    enable_write=False,
):
    if not authorized:
        raise ReservationV2Error("OPERATION_NOT_AUTHORIZED")

    if not enable_write:
        raise ReservationV2Error("WRITES_DISABLED")

    if not session.in_transaction():
        raise ReservationV2Error("TRANSACTION_REQUIRED")

    result = allocate_domain_v2(
        session=session,
        operation_id=operation_id,
        root=PILOT_ROOT,
        slug=slug,
        enable_write=True,
    )

    return {
        "operation_id": str(operation_id),
        "root": result["root"],
        "hostname": result["hostname"],
        "slot": result["slot"],
        "reused": result["reused"],
        "job_created": False,
        "published": False,
    }
