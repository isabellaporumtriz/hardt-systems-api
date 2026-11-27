"""Argos: claim safe for already-approved enterprise operations.

Adds NO permission and NO operation, and never changes winners. Relies on
enterprise_authorization_v2.verify_enterprise_authorization_v2.
"""
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import text
from app.argos.models import ArgosJob, ArgosOperation, ArgosMetaAssignment
from app.argos.meta_pool import mark_login_pending
from app.argos.enterprise_authorization_v2 import verify_enterprise_authorization_v2

# Domain buying is handled by the existing Cloudflare autopilot; WABA is manual.
_ACTIONS = (
    "ALLOCATE_SUBDOMAIN", "CREATE_LANDING_PAGE", "LOGIN_META",
    "CREATE_BUSINESS", "META_DOMAIN", "BUSINESS_INFO",
)


def claim_next_authorized_job(session, *, worker_id):
    if not worker_id or len(str(worker_id)) > 120:
        raise ValueError("WORKER_ID_INVALID")
    # SQL locks candidate rows, preserving queued jobs in unrelated operations.
    rows = session.execute(text("""
        SELECT j.id
          FROM argos_jobs AS j
          JOIN argos_operations AS o ON o.id = j.operation_id
          JOIN argos_v2_enterprise_authorizations AS a
            ON a.operation_id = o.id
         WHERE j.status = 'queued'
           AND j.action IN (
             'ALLOCATE_SUBDOMAIN', 'CREATE_LANDING_PAGE', 'LOGIN_META',
             'CREATE_BUSINESS', 'META_DOMAIN', 'BUSINESS_INFO'
           )
           AND o.status = 'active'
           AND o.created_by_user_id IS NOT NULL
           AND a.authorized_by_user_id = o.created_by_user_id
           AND a.revoked_at IS NULL
         ORDER BY j.created_at ASC
         LIMIT 200
         FOR UPDATE OF j SKIP LOCKED
    """)).scalars().all()

    for raw_id in rows:
        job = session.get(ArgosJob, raw_id)
        if not job or job.status != "queued" or job.action not in _ACTIONS:
            continue
        operation = session.get(ArgosOperation, job.operation_id)
        if operation is None:
            continue
        # DELTA is an explicit project fixture, not a real production client.
        company = operation.company_data if isinstance(operation.company_data, dict) else {}
        cnpj = ''.join(ch for ch in str(company.get('cnpj') or '') if ch.isdigit())
        if cnpj == '50172318000128':
            continue
        if not verify_enterprise_authorization_v2(session, operation=operation):
            continue

        if job.action == "LOGIN_META":
            payload = job.payload or {}
            raw_assignment = str(payload.get("meta_assignment_id") or "").strip()
            try:
                assignment_id = UUID(raw_assignment)
            except (ValueError, TypeError):
                # Do not consume broken/legacy assignment.
                continue
            assignment = session.get(ArgosMetaAssignment, assignment_id)
            if (assignment is None or assignment.operation_id != job.operation_id
                    or assignment.status not in ("reserved", "login_pending")):
                continue
            if assignment.status == "reserved":
                mark_login_pending(session, assignment_id=assignment.id)
            else:
                assignment.last_error = None
        if job.action == "CREATE_BUSINESS":
            # A fresh and correctly-bound profile is mandatory.
            if not str((job.payload or {}).get("profile_ref") or "").strip():
                continue

        job.status = "running"
        job.worker_id = str(worker_id)
        job.claimed_at = datetime.now(timezone.utc)
        operation.last_message = f"{job.action} em execução por {worker_id}."
        session.commit()
        session.refresh(job)
        return job

    session.rollback()
    return None
