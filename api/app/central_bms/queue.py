"""A single PostgreSQL-backed dispatcher shared by all API processes."""
from contextlib import asynccontextmanager
import asyncio
import logging
import re
import threading

from sqlalchemy.orm import Session

from app.core.database import engine
from . import providers
from .store import config, rows, run, tier_limit

LOGGER = logging.getLogger(__name__)
LOCK = 504681291
RESTRICTIONS = {"368": "Restrição da Meta", "131031": "Conta bloqueada", "131048": "Restrição por spam"}


def claim(db):
    candidates = rows(db, """
        SELECT m.id,m.phone,m.variables,c.variables AS patterns,c.pacing,c.id AS campaign_id,
               t.name,t.language,n.id AS sender_id,n.external_id,n.provider,b.name AS account_name,
               b.daily_limit,n.tier,
               (SELECT count(*) FROM central_bms.messages used JOIN central_bms.senders s ON s.id=used.sender_id
                WHERE s.account_id=b.id AND used.attempted_at>now()-interval '24 hours') AS usage
        FROM central_bms.campaigns c
        JOIN central_bms.templates t ON t.id=c.template_id
        JOIN central_bms.approvals a ON a.template_id=t.id AND a.account_id=ANY(c.accounts) AND a.status='APPROVED'
        JOIN central_bms.accounts b ON b.id=a.account_id
        JOIN central_bms.senders n ON n.account_id=b.id
        CROSS JOIN LATERAL (
            SELECT m.id,m.phone,m.variables FROM central_bms.messages m
            WHERE m.campaign_id=c.id AND m.status='queued'
              AND NOT EXISTS (SELECT 1 FROM central_bms.opt_out o WHERE o.phone=m.phone)
            ORDER BY m.id LIMIT 1
        ) m
        WHERE c.status='running' AND c.scheduled_at<=now()
          AND b.active AND b.archived_at IS NULL AND n.active AND n.hold_reason IS NULL AND n.status='CONNECTED'
          AND (n.last_attempt_at IS NULL OR n.last_attempt_at<=now()-make_interval(secs=>60.0/c.pacing))
        ORDER BY n.last_attempt_at NULLS FIRST,c.created_at,m.id
        LIMIT 500
    """)
    for item in candidates:
        maximum = tier_limit(item["tier"])
        manual = item["daily_limit"]
        ceiling = min(maximum, manual) if maximum and manual else maximum or manual
        if ceiling is None or item["usage"] >= ceiling:
            continue
        locked = run(db, """
            UPDATE central_bms.messages m SET status='dispatching', sender_id=:sender, attempted_at=now(),updated_at=now()
            FROM central_bms.campaigns c WHERE m.id=:id AND m.status='queued'
            AND c.id=m.campaign_id AND c.status='running'
            AND NOT EXISTS (SELECT 1 FROM central_bms.opt_out WHERE phone=m.phone)
            RETURNING m.id
        """, sender=item["sender_id"], id=item["id"]).scalar_one_or_none()
        if locked:
            run(db, "UPDATE central_bms.senders SET last_attempt_at=now() WHERE id=:id", id=item["sender_id"])
            db.commit()
            return item
    return None


def dispatch(db, item, cfg):
    data = {**item["variables"], "bm": item["account_name"], "telefone": item["phone"]}
    values = [re.sub(r"\{([^{}]+)\}", lambda m: data.get(m[1].strip().lower(), ""), pattern).strip()
              for pattern in item["patterns"]]
    status, identifier, error = "failed", None, None
    if any(not value for value in values):
        error = "Variável sem valor"
    else:
        try:
            identifier = providers.send_message(item, cfg, values)
            status = "accepted"
        except providers.ProviderError as exc:
            error = str(exc)
            if exc.uncertain:
                status = "uncertain"
            if exc.code in RESTRICTIONS:
                restrict(db, item["id"], RESTRICTIONS[exc.code])
    run(db, """
        UPDATE central_bms.messages SET status=:status,provider_id=:provider_id,error=:error,updated_at=now()
        WHERE id=:id AND status='dispatching'
    """, status=status, provider_id=identifier, error=error, id=item["id"])
    db.commit()


def restrict(db, message_id, reason):
    run(db, """
        UPDATE central_bms.senders SET hold_reason=:reason, active=false
        FROM central_bms.messages m WHERE m.id=:id AND central_bms.senders.id=m.sender_id
    """, reason=reason, id=message_id)
    # Enforcement errors hold the campaign rather than choosing another sender.
    run(db, """
        UPDATE central_bms.campaigns SET status='restricted' FROM central_bms.messages m
        WHERE m.id=:id AND central_bms.campaigns.id=m.campaign_id AND central_bms.campaigns.status='running'
    """, id=message_id)


def maintain_templates(db, cfg):
    work = rows(db, """
        SELECT a.*,t.name,t.language,t.category,t.components,b.provider,
               CASE WHEN b.provider='meta' THEN b.external_id ELSE
                (SELECT n.external_id FROM central_bms.senders n WHERE n.account_id=b.id ORDER BY n.id LIMIT 1) END AS target
        FROM central_bms.approvals a JOIN central_bms.templates t ON t.id=a.template_id
        JOIN central_bms.accounts b ON b.id=a.account_id
        WHERE b.active AND b.archived_at IS NULL AND
          (a.status='QUEUED' OR (a.status IN ('SUBMITTING','PENDING','IN_REVIEW','SUBMITTED','IN_APPEAL','UNKNOWN','APPROVED')
                                AND a.updated_at < now()-interval '1 minute'))
        ORDER BY a.updated_at LIMIT 3
    """)
    for item in work:
        if not item["target"]:
            status, identifier, reason = "ERROR", None, "BM sem remetente configurado"
        else:
            status, identifier, reason = "UNKNOWN", None, None
            queued = item["status"] == "QUEUED"
            if queued:
                item["updated_at"] = update_template(db, item, "SUBMITTING", None, None)
                if not item["updated_at"]:
                    continue
            try:
                result = providers.lookup_template(item["provider"], cfg, item["target"], item)
                if result is None and queued:
                    result = providers.create_template(item["provider"], cfg, item["target"], item)
                if result:
                    status, identifier = str(result.get("status") or "PENDING").upper(), result.get("id")
                    reason = result.get("rejected_reason") or result.get("rejectedReason")
            except providers.ProviderError as exc:
                status = "UNKNOWN" if exc.uncertain or item["status"] == "APPROVED" else "ERROR"
                reason = str(exc)
        update_template(db, item, status, identifier, reason)


def update_template(db, item, status, identifier, reason):
    changed = run(db, """
        UPDATE central_bms.approvals SET status=:status,external_id=coalesce(:external,external_id),
            reason=:reason,updated_at=now() WHERE template_id=:template AND account_id=:account
          AND updated_at=:previous RETURNING updated_at
    """, status=status, external=str(identifier) if identifier else None,
        reason=str(reason)[:500] if reason else None, template=item["template_id"], account=item["account_id"],
        previous=item["updated_at"]).scalar_one_or_none()
    db.commit()
    return changed


def tick():
    with engine.connect() as connection:
        if not connection.exec_driver_sql("SELECT pg_try_advisory_lock(%s)", (LOCK,)).scalar_one():
            return
        connection.commit()
        try:
            with Session(bind=connection) as db:
                if not run(db, "SELECT to_regclass('central_bms.config')").scalar_one():
                    return
                cfg = config(db)
                if cfg.get("worker_enabled") != "true":
                    return
                run(db, """
                    UPDATE central_bms.messages SET status='uncertain',error='Resultado pendente de confirmação',updated_at=now()
                    WHERE status='dispatching' AND attempted_at<now()-interval '2 minutes'
                """)
                run(db, """
                    UPDATE central_bms.messages m SET status='ignored',updated_at=now()
                    WHERE m.status='queued' AND EXISTS(SELECT 1 FROM central_bms.opt_out WHERE phone=m.phone)
                """)
                run(db, """
                    UPDATE central_bms.campaigns c SET status='completed' WHERE status='running'
                    AND NOT EXISTS(SELECT 1 FROM central_bms.messages m WHERE m.campaign_id=c.id
                                   AND m.status IN ('queued','dispatching','uncertain'))
                """)
                db.commit()
                run(db, """
                    INSERT INTO central_bms.config VALUES ('heartbeat',now()::text)
                    ON CONFLICT (name) DO UPDATE SET value=excluded.value
                """)
                db.commit()
                item = claim(db) if cfg.get("sending_enabled") == "true" else None
                if item:
                    dispatch(db, item, cfg)
                maintain_templates(db, cfg)
        finally:
            connection.exec_driver_sql("SELECT pg_advisory_unlock(%s)", (LOCK,))
            connection.commit()


def poll(stop):
    while not stop.is_set():
        try:
            tick()
        except Exception as exc:
            # Avoid provider response bodies, parameters and contact data in logs.
            LOGGER.warning("Central BMs tick: %s", type(exc).__name__)
        stop.wait(2)


class WebhookAccessFilter(logging.Filter):
    def filter(self, record):
        return not any(
            isinstance(value, str) and value.startswith("/webhooks/whatsapp/")
            for value in record.args or ()
        )


@asynccontextmanager
async def lifespan(app):
    logging.getLogger("uvicorn.access").addFilter(WebhookAccessFilter())
    stop = threading.Event()
    thread = threading.Thread(target=poll, args=(stop,), daemon=True, name="central-bms")
    thread.start()
    try:
        yield
    finally:
        stop.set()
        await asyncio.to_thread(thread.join, 20)
