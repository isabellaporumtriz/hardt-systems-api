"""Argos V2 domain-entry policy.

Does not create jobs, buy domains or grant authorization.
"""

import os
from uuid import UUID


class DomainEntryPolicyError(RuntimeError):
    pass


def resolve_domain_entry_mode_v2(operation):
    """Return LEGACY, V2 or BLOCKED.

    LEGACY: V2 pilot disabled.
    V2: exact selected operation.
    BLOCKED: pilot enabled, different operation.
    """
    if os.environ.get("ARGOS_DOMAIN_V2_PILOT") != "1":
        return "LEGACY"

    raw = os.environ.get(
        "ARGOS_DOMAIN_V2_PILOT_OPERATION_ID", ""
    ).strip()

    try:
        selected = UUID(raw)
        current = UUID(str(operation.id))
    except (TypeError, ValueError):
        raise DomainEntryPolicyError(
            "V2_PILOT_OPERATION_ID_INVALID"
        )

    if selected != current:
        return "BLOCKED"

    return "V2"


# ARGOS_V2_PERSISTED_ENTRY_POLICY
def resolve_persisted_domain_entry_mode_v2(session, operation):
    """Decide o motor sem conceder autorizações ou criar jobs.

    V2: seleção explicitamente ativa.
    BLOCKED: seleção ausente ou desativada.
    Erros de banco e estados inválidos propagam (fail-closed).
    """
    from app.argos.domain_selection_repository_v2 import (
        resolve_persisted_domain_selection_v2,
    )

    selected = resolve_persisted_domain_selection_v2(
        session, operation
    )

    if selected == "V2":
        return "V2"

    if selected in ("UNSELECTED", "DISABLED"):
        return "BLOCKED"

    raise DomainEntryPolicyError(
        "V2_PERSISTED_SELECTION_UNKNOWN"
    )
