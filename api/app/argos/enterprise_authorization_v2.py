"""Server-side verification of Argos V2 enterprise authorization.

This module does not grant authorization or commit transactions.
"""

from sqlalchemy import text

REQUIRED_SCOPE = "ARGOS_V2_DOMAIN_ONBOARDING"


def _cnpj(value):
    return "".join(char for char in str(value or "") if char.isdigit())


def verify_enterprise_authorization_v2(
    session,
    *,
    operation,
):
    """Return True only for a matching, non-revoked authorization."""
    company_data = operation.company_data

    if not isinstance(company_data, dict):
        return False

    cnpj = _cnpj(company_data.get("cnpj"))
    if len(cnpj) != 14:
        return False

    creator_id = operation.created_by_user_id
    if creator_id is None:
        return False

    record = session.execute(
        text("""
            SELECT
                cnpj,
                authorized_by_user_id,
                scope,
                evidence_reference,
                authorized_at,
                revoked_at
            FROM argos_v2_enterprise_authorizations
            WHERE operation_id = :operation_id
        """),
        {"operation_id": operation.id},
    ).mappings().one_or_none()

    if record is None:
        return False

    if record["revoked_at"] is not None:
        return False

    if _cnpj(record["cnpj"]) != cnpj:
        return False

    if str(record["authorized_by_user_id"]) != str(creator_id):
        return False

    if record["scope"] != REQUIRED_SCOPE:
        return False

    if not str(record["evidence_reference"] or "").strip():
        return False

    if record["authorized_at"] is None:
        return False

    return True
