"""Persistence and input normalization for Central de BMs."""
import csv
import io
import re
from uuid import uuid4

from sqlalchemy import text

from app.core.crypto import decrypt_sensitive_value, encrypt_sensitive_value

SECRETS = frozenset({"meta_token", "meta_app_secret", "meta_verify_token", "infobip_key", "infobip_webhook_secret"})
TIERS = {
    "50": 50, "250": 250, "1K": 1000, "2K": 2000, "10K": 10000,
    "100K": 100000, "UNLIMITED": 1_000_000_000,
}
OPT_OUT = {"sair", "parar", "stop", "cancelar", "unsubscribe", "pare"}

def run(db, sql, **params):
    return db.execute(text(sql), params)


def rows(db, sql, **params):
    return [dict(row) for row in run(db, sql, **params).mappings()]


def config(db):
    return dict(run(db, "SELECT name,value FROM central_bms.config").all())


def set_config(db, name, value):
    if name in SECRETS:
        value = encrypt_sensitive_value(value)
    run(db, """
        INSERT INTO central_bms.config VALUES (:name,:value)
        ON CONFLICT (name) DO UPDATE SET value=excluded.value
    """, name=name, value=value)


def secret(values, key):
    value = values.get(key)
    return decrypt_sensitive_value(value) if value else None


def event(db, actor, action, target):
    run(db, """
        INSERT INTO central_bms.events (actor_id,action,object_id) VALUES (:actor,:action,:target)
    """, actor=actor, action=action, target=str(target))


def normalize_phone(value):
    compact = re.sub(r"[\s()+.-]", "", value or "")
    return compact if re.fullmatch(r"[1-9][0-9]{7,14}", compact) else None


def tier_limit(tier):
    match = re.fullmatch(r"(?:TIER|LIMIT)_(\d+K?|UNLIMITED)", (tier or "").upper())
    return TIERS.get(match[1]) if match else None


def contacts(csv_text):
    dialect = csv.Sniffer().sniff(csv_text.splitlines()[0], delimiters=",;") if any(
        mark in csv_text.splitlines()[0] for mark in ",;"
    ) else "excel"
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")), dialect=dialect)
    names = [name.strip().lower() for name in reader.fieldnames or []]
    if not {"telefone", "consentimento"} <= set(names) or len(names) != len(set(names)):
        raise ValueError("Inclua as colunas telefone e consentimento no CSV.")
    valid, skipped = {}, 0
    for index, row in enumerate(reader):
        if index >= 20_000:
            raise ValueError("Limite de 20 mil linhas por campanha.")
        if None in row:
            skipped += 1
            continue
        data = {key.strip().lower(): (value or "").strip() for key, value in row.items()}
        phone = normalize_phone(data.get("telefone"))
        if not phone or phone in valid or data.get("consentimento", "").lower() not in {"sim", "true", "yes", "1"}:
            skipped += 1
            continue
        valid[phone] = data
    return valid, skipped


def upsert_account(db, provider, external_id, name):
    return run(db, """
        INSERT INTO central_bms.accounts (id,provider,external_id,name)
        VALUES (:id,:provider,:external,:name)
        ON CONFLICT (provider,external_id) DO UPDATE SET external_id=excluded.external_id
        RETURNING id
    """, id=uuid4(), provider=provider, external=external_id, name=name).scalar_one()


def upsert_sender(db, account_id, provider, sender):
    run(db, """
        INSERT INTO central_bms.senders (id,account_id,provider,external_id,phone,verified_name,quality,tier,status)
        VALUES (:id,:account,:provider,:external,:phone,:verified_name,:quality,:tier,:status)
        ON CONFLICT (provider,external_id) DO UPDATE SET phone=excluded.phone,verified_name=excluded.verified_name,
            quality=excluded.quality,tier=excluded.tier,status=excluded.status
        WHERE central_bms.senders.account_id=excluded.account_id
    """, id=uuid4(), account=account_id, provider=provider, external=sender["id"], phone=sender["phone"],
        verified_name=sender.get("verified_name"), quality=sender.get("quality"),
        tier=sender.get("tier"), status=sender.get("status"))
