"""Read the profile import registry and reuse Argos enterprise authorization checks."""

from sqlalchemy import select, text

from app.argos.bm_admin import build_bm_state_map
from app.argos.enterprise_authorization_v2 import verify_enterprise_authorization_v2
from app.argos.models import ArgosMetaAssignment, ArgosMetaProfile, ArgosOperation


def registered_profile_ref(db, profile_id):
    refs = db.execute(text("""
        WITH imports AS (
            SELECT profile_ref, result ->> 'adspower_profile_id' AS profile_id
            FROM argos_control_jobs
            WHERE action = 'IMPORT_ADSPOWER_PROFILE' AND status = 'succeeded'
              AND profile_ref IS NOT NULL AND profile_ref = result ->> 'profile_ref'
        )
        SELECT DISTINCT profile_ref FROM imports WHERE profile_id = :profile_id
          AND (SELECT count(DISTINCT candidate.profile_ref) FROM imports candidate
               WHERE candidate.profile_id = :profile_id) = 1
          AND NOT EXISTS (
              SELECT 1 FROM imports other
              WHERE other.profile_ref = imports.profile_ref
                AND other.profile_id <> imports.profile_id
          )
    """), {"profile_id": profile_id}).scalars().all()
    return refs[0] if len(refs) == 1 else None


def registry_businesses(db, profile_ref):
    if profile_ref is None:
        return []
    rows = db.execute(
        select(ArgosMetaAssignment.business_id, ArgosOperation)
        .join(ArgosMetaProfile, ArgosMetaProfile.id == ArgosMetaAssignment.meta_profile_id)
        .join(ArgosOperation, ArgosOperation.id == ArgosMetaAssignment.operation_id)
        .where(
            ArgosMetaProfile.profile_ref == profile_ref,
            ArgosMetaAssignment.status != "released",
            ArgosOperation.status.in_(("active", "completed")),
        )
    )
    records = {}
    for assigned_business_id, operation in rows:
        if assigned_business_id and operation.business_id and assigned_business_id != operation.business_id:
            continue
        business_id = assigned_business_id or operation.business_id or ""
        if not (business_id.isascii() and business_id.isdigit() and
                len(business_id) <= 40 and not business_id.startswith("0")):
            continue
        # Operation authorization is a prerequisite. The profile-specific OAuth
        # grant is independently required by Graph for the particular asset.
        if verify_enterprise_authorization_v2(db, operation=operation):
            company = getattr(operation, "company_data", None)
            manual = (company or {}).get("manual_bm") if isinstance(company, dict) else None
            capacity = manual.get("message_capacity") if isinstance(manual, dict) else None
            records[business_id] = {
                "business_id": business_id,
                "name": getattr(operation, "company_name", None),
                "historical_message_capacity": capacity if type(capacity) is int and capacity > 0 else None,
                "source": "AR_GO_REGISTRY",
            }
    ids = set(records)
    if not ids:
        return []
    references = set(db.execute(
        select(ArgosOperation.id, ArgosOperation.business_id)
        .where(ArgosOperation.business_id.in_(ids))
        .union(
            select(ArgosMetaAssignment.operation_id, ArgosMetaAssignment.business_id)
            .where(ArgosMetaAssignment.business_id.in_(ids))
        )
    ))
    states = build_bm_state_map(db, sorted({operation_id for operation_id, _ in references}))
    for operation_id, business_id in references:
        state = states[operation_id]["status"]
        existing = records[business_id].get("status")
        if state == "SOLD" or (state == "DISCARDED" and existing != "SOLD"):
            records[business_id]["status"] = state
    for item in records.values():
        item.setdefault("status", "REGISTERED")
    return [records[business_id] for business_id in sorted(records)]


def business_targets(db, profile_ref):
    return [item["business_id"] for item in registry_businesses(db, profile_ref)
            if item["status"] == "REGISTERED"]
