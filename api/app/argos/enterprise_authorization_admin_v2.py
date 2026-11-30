"""Controlled authorization management for Argos V2.

Requires externally validated evidence and a caller authorized to register it.
Does not commit transactions.
"""

from uuid import uuid4
from sqlalchemy import text

SCOPE = "ARGOS_V2_DOMAIN_ONBOARDING"


class EnterpriseAuthorizationError(RuntimeError):
    pass


def grant_enterprise_authorization_v2(
    session,
    *,
    operation,
    admin_user_id,
    evidence_reference,
    evidence_verified=False,
):
    if evidence_verified is not True:
        raise EnterpriseAuthorizationError(
            "ENTERPRISE_EVIDENCE_NOT_VERIFIED"
        )

    if (
        not admin_user_id
        or str(admin_user_id) != str(operation.created_by_user_id)
    ):
        raise EnterpriseAuthorizationError(
            "AUTHORIZATION_ADMIN_MISMATCH"
        )

    data = operation.company_data
    if not isinstance(data, dict):
        raise EnterpriseAuthorizationError("COMPANY_DATA_INVALID")

    cnpj = "".join(
        character for character in str(data.get("cnpj") or "")
        if character.isdigit()
    )

    if len(cnpj) != 14:
        raise EnterpriseAuthorizationError("CNPJ_INVALID")

    reference = str(evidence_reference or "").strip()
    if len(reference) < 8:
        raise EnterpriseAuthorizationError(
            "EVIDENCE_REFERENCE_INVALID"
        )

    existing = session.execute(
        text("""
            SELECT id, revoked_at
            FROM argos_v2_enterprise_authorizations
            WHERE operation_id = :operation_id
            FOR UPDATE
        """),
        {"operation_id": operation.id},
    ).mappings().one_or_none()

    if existing:
        raise EnterpriseAuthorizationError(
            "AUTHORIZATION_ALREADY_EXISTS"
        )

    authorization_id = uuid4()

    session.execute(
        text("""
            INSERT INTO argos_v2_enterprise_authorizations (
                id,
                operation_id,
                cnpj,
                authorized_by_user_id,
                evidence_reference,
                scope
            )
            VALUES (
                :id, :operation_id, :cnpj,
                :admin_id, :evidence, :scope
            )
        """),
        {
            "id": authorization_id,
            "operation_id": operation.id,
            "cnpj": cnpj,
            "admin_id": admin_user_id,
            "evidence": reference,
            "scope": SCOPE,
        },
    )

    return authorization_id


def revoke_enterprise_authorization_v2(
    session,
    *,
    operation_id,
    admin_user_id,
):
    result = session.execute(
        text("""
            UPDATE argos_v2_enterprise_authorizations
            SET revoked_at = NOW()
            WHERE operation_id = :operation_id
              AND authorized_by_user_id = :admin_id
              AND revoked_at IS NULL
        """),
        {
            "operation_id": operation_id,
            "admin_id": admin_user_id,
        },
    )

    if result.rowcount != 1:
        raise EnterpriseAuthorizationError(
            "AUTHORIZATION_NOT_FOUND_OR_REVOKED"
        )
