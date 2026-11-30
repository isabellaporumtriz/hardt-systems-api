"""Verified delivery reports and opt-outs from the two providers."""
from base64 import b64encode
import hashlib
import hmac
import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from .queue import RESTRICTIONS, restrict
from .store import OPT_OUT, config, normalize_phone, run, secret

router = APIRouter(prefix="/webhooks/whatsapp", tags=["WhatsApp Webhooks"])
DB = Annotated[Session, Depends(get_db)]
STATES = {"sent": "accepted", "delivered": "delivered", "read": "read", "failed": "failed"}


def equal(provided, expected):
    return bool(expected and provided and hmac.compare_digest(provided.encode(), expected.encode()))


def signed_meta(raw, provided, key):
    if not key:
        return False
    expected = "sha256=" + hmac.new(key.encode(), raw, hashlib.sha256).hexdigest()
    return equal(provided, expected)


async def payload(request):
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > 2_000_000:
            raise HTTPException(413, "Corpo muito grande.")
    return bytes(data)


def decoded(data):
    try:
        result = json.loads(data)
    except (ValueError, UnicodeError):
        raise HTTPException(400, "JSON inválido.") from None
    if not isinstance(result, dict):
        raise HTTPException(400, "JSON inválido.")
    return result


def opt_out(db, phone, content):
    number = normalize_phone(phone)
    if number and isinstance(content, str) and content.strip().casefold().strip("!.") in OPT_OUT:
        run(db, """
            INSERT INTO central_bms.opt_out (phone,reason) VALUES (:phone,'Resposta de exclusão')
            ON CONFLICT DO NOTHING
        """, phone=number)


def message_state(db, provider, external, local, status, code=None):
    try:
        local_id = UUID(local) if local else None
    except (ValueError, AttributeError, TypeError):
        local_id = None
    if not status or not external:
        return
    allowed = {
        "accepted": ["dispatching", "uncertain"],
        "delivered": ["dispatching", "uncertain", "accepted"],
        "read": ["dispatching", "uncertain", "accepted", "delivered"],
        "failed": ["dispatching", "uncertain", "accepted"],
    }[status]
    changed = run(db, """
        UPDATE central_bms.messages m SET status=:status,provider_id=coalesce(m.provider_id,:external),
            error=:error,updated_at=now()
        FROM central_bms.senders n WHERE n.id=m.sender_id AND n.provider=:provider AND
          (m.provider_id=:external OR (m.id=:id AND (m.provider_id IS NULL OR m.provider_id=:external)))
          AND m.status=ANY(:allowed)
        RETURNING m.id
    """, provider=provider, external=external, id=local_id, status=status,
        error=str(code)[:60] if code else None, allowed=allowed).scalars().all()
    if provider == "meta" and str(code) in RESTRICTIONS:
        for message_id in changed:
            restrict(db, message_id, RESTRICTIONS[str(code)])


@router.get("/meta")
def verify_meta(request: Request, db: DB):
    query = request.query_params
    challenge = query.get("hub.challenge", "")
    if (query.get("hub.mode") != "subscribe"
            or not equal(query.get("hub.verify_token"), secret(config(db), "meta_verify_token"))
            or not challenge.isascii() or not challenge.isdigit() or len(challenge) > 64):
        raise HTTPException(403, "Verificação recusada.")
    return PlainTextResponse(challenge)


async def authenticate_meta(request, db):
    raw = await payload(request)
    if not signed_meta(raw, request.headers.get("X-Hub-Signature-256"), secret(config(db), "meta_app_secret")):
        raise HTTPException(403, "Assinatura inválida.")
    return decoded(raw)


@router.post("/meta")
async def meta(request: Request, db: DB):
    data = await authenticate_meta(request, db)
    for entry in data.get("entry", []):
        waba = str(entry.get("id", ""))
        for change in entry.get("changes", []):
            value = change.get("value") or {}
            if change.get("field") == "message_template_status_update":
                status = str(value.get("event") or "").upper()
                if status:
                    run(db, """
                        UPDATE central_bms.approvals a SET status=:status,reason=:reason,updated_at=now(),
                            external_id=coalesce(a.external_id,:external)
                        FROM central_bms.accounts b,central_bms.templates t
                        WHERE a.account_id=b.id AND a.template_id=t.id AND b.provider='meta' AND b.external_id=:waba
                        AND (a.external_id=:external OR (t.name=:name AND t.language=:language))
                    """, status=status, reason=str(value.get("reason") or "")[:500] or None,
                         external=str(value.get("message_template_id") or "") or None, waba=waba,
                         name=value.get("message_template_name"), language=value.get("message_template_language"))
                continue
            if change.get("field") != "messages":
                continue
            for message in value.get("messages", []):
                opt_out(db, message.get("from"), (message.get("text") or {}).get("body"))
            for delivery in value.get("statuses", []):
                code = (delivery.get("errors") or [{}])[0].get("code")
                message_state(db, "meta", delivery.get("id"), delivery.get("biz_opaque_callback_data"),
                              STATES.get(delivery.get("status")), code)
    db.commit()
    return {"ok": True}


@router.post("/infobip")
async def infobip(request: Request, db: DB):
    credential = secret(config(db), "infobip_webhook_secret")
    expected = "Basic " + b64encode(f"central-bms:{credential}".encode()).decode() if credential else None
    if not (equal(request.headers.get("Authorization"), expected)
            or equal(request.headers.get("X-Central-Webhook-Secret"), credential)):
        raise HTTPException(403, "Segredo inválido.")
    data = decoded(await payload(request))
    for entry in data.get("results", []):
        if (message := entry.get("message")) and isinstance(message, dict):
            opt_out(db, entry.get("from"), message.get("text"))
        report = entry.get("status") or {}
        group = report.get("groupName")
        status = {"REJECTED": "failed", "UNDELIVERABLE": "failed", "EXPIRED": "failed",
                  "DELIVERED": "delivered", "SEEN": "read"}.get(group)
        if entry.get("seenAt") or entry.get("event") in {"READ", "SEEN"}:
            status = "read"
        identifier = entry.get("messageId")
        message_state(db, "infobip", identifier, identifier, status, report.get("id") if status == "failed" else None)
    db.commit()
    return {"ok": True}
