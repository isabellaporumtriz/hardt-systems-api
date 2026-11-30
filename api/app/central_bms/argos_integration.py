"""Read confirmed Argos records and reconcile only already shared WABAs."""
import json
import re

from app.argos.enterprise_authorization_v2 import verify_enterprise_authorization_v2
from app.argos.fleet_registry import business_targets, registered_profile_ref
from app.argos.models import ArgosOperation
from . import providers
from .store import config, event, normalize_phone, rows, run, upsert_account, upsert_sender

PARTNER_BUSINESS_ID = "2163670657914564"
SYSTEM_USER_ID = "61596675761110"


def numeric_id(value):
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{4,39}", value) is not None


def candidates(db):
    result, eligible = {}, {}

    def allowed(profile_ref, business_id):
        if not profile_ref or not numeric_id(business_id):
            return False
        if profile_ref not in eligible:
            eligible[profile_ref] = set(business_targets(db, profile_ref))
        return business_id in eligible[profile_ref]

    def add(waba, business, name, tier, at, source):
        if not numeric_id(waba):
            return
        item = result.setdefault(waba, {"waba_id": waba, "business_id": business,
            "name": name, "tier": tier, "observed_at": at, "sources": [],
            "identity_conflict": False})
        if item["business_id"] != business:
            item["identity_conflict"] = True
        if source not in item["sources"]:
            item["sources"].append(source)

    fleet = rows(db, """
        SELECT a.last_consulted_at,p.profile_id,b.item
        FROM argos_fleet_profiles p JOIN argos_fleet_audits a ON a.id=p.audit_id
        CROSS JOIN LATERAL jsonb_array_elements(p.observation -> 'businesses') b(item)
        WHERE p.observation ->> 'source'='meta_official'
          AND jsonb_typeof(b.item -> 'waba_ids')='array'
        ORDER BY a.last_consulted_at DESC NULLS LAST,a.id DESC
    """)
    profiles = {}
    for row in fleet:
        bm = row["item"]
        profile_id = row["profile_id"]
        if profile_id not in profiles:
            profiles[profile_id] = registered_profile_ref(db, profile_id)
        if allowed(profiles[profile_id], bm.get("business_id")):
            for waba in bm["waba_ids"]:
                add(waba, bm["business_id"], bm.get("name"), bm.get("tier"),
                    row["last_consulted_at"], "ARGOS_FLEET_META")

    jobs = rows(db, """
        SELECT j.operation_id,j.finished_at,j.result
        FROM argos_jobs j JOIN argos_operations o ON o.id=j.operation_id
        WHERE j.action='WABA' AND j.status='succeeded' AND lower(trim(j.result ->> 'status'))='succeeded'
          AND j.result::jsonb -> 'waba_created'='true'::jsonb AND j.result ->> 'waba_id' ~ '^[0-9]+$'
          AND j.result ->> 'business_id'=o.business_id
          AND j.result ->> 'profile_ref'=j.payload ->> 'profile_ref'
          AND coalesce(j.payload ->> 'business_id',o.business_id)=o.business_id
          AND o.status IN ('active','completed')
        ORDER BY j.finished_at DESC NULLS LAST,j.id DESC
    """)
    for row in jobs:
        data = row["result"]
        business = data.get("business_id")
        if not allowed(data.get("profile_ref"), business):
            continue
        operation = db.get(ArgosOperation, row["operation_id"])
        if operation and verify_enterprise_authorization_v2(db, operation=operation):
            add(data["waba_id"], business, operation.company_name, None, row["finished_at"], "ARGOS_WABA_JOB")
    return result


def shared_ids(cfg):
    return {
        str(item["id"]) for item in providers.pages(
            cfg, f"/{PARTNER_BUSINESS_ID}/client_whatsapp_business_accounts", "id",
        ) if item.get("id")
    }


def is_assigned(cfg, waba):
    return any(str(item.get("id")) == SYSTEM_USER_ID for item in providers.pages(
        cfg, f"/{waba}/assigned_users", "id,tasks", {"business": PARTNER_BUSINESS_ID},
    ))


def real_connected(numbers):
    return [
        sender for sender in numbers
        if sender.get("status") == "CONNECTED"
        and (phone := normalize_phone(sender.get("phone")))
        and not phone.startswith("1555")
    ]


def provider_reason(context, exc):
    details = f"HTTP {exc.status}" if exc.status else "resposta indisponível"
    if exc.code:
        details += f", código {exc.code}"
    return f"{context} ({details})."


def reconcile(db, actor_id=None, selected=None):
    cfg = config(db)
    records = candidates(db)
    items = [records[waba] for waba in sorted(records) if selected is None or selected == waba]
    if not items:
        return []
    try:
        shared = shared_ids(cfg)
        share_failure = None
    except providers.ProviderError as exc:
        shared = set()
        share_failure = provider_reason("Não foi possível confirmar o compartilhamento", exc)

    output = []
    for original in items:
        item = {**original, "shared": None, "assigned": None, "connected": None,
                "ready": False, "account_id": None, "imported": False, "reasons": []}
        output.append(item)
        waba = item["waba_id"]
        if item["identity_conflict"]:
            item["reasons"].append("Identidades empresariais divergentes no Argos.")
            continue
        if share_failure:
            item["reasons"].append(share_failure)
            continue
        item["shared"] = waba in shared
        if not item["shared"]:
            item["reasons"].append("O portfólio hardt.studiio não confirmou esta WABA como compartilhada.")
            continue
        if actor_id is not None:
            run(db, "SELECT pg_advisory_xact_lock(hashtextextended(:key,0))", key=f"central-argos-waba:{waba}")
        try:
            item["assigned"] = is_assigned(cfg, waba)
            if not item["assigned"] and actor_id is not None:
                identity = providers.request("meta", cfg, "GET", "/me", {"fields": "id"})
                if str(identity.get("id")) != SYSTEM_USER_ID:
                    item["reasons"].append("A credencial atual não confirmou a identidade do usuário central-bms.")
                else:
                    # Recheck the partner relationship before granting permission on the asset.
                    if waba not in shared_ids(cfg):
                        item["shared"] = False
                        item["reasons"].append("Compartilhamento deixou de estar disponível.")
                        continue
                    providers.request("meta", cfg, "POST", f"/{waba}/assigned_users",
                                      {"user": SYSTEM_USER_ID, "tasks": json.dumps(["MANAGE"])})
                    event(db, actor_id, "ARGOS_META_ASSIGNMENT_REQUESTED", waba)
                    item["assigned"] = is_assigned(cfg, waba)
            if not item["assigned"]:
                item["reasons"].append("A atribuição do usuário central-bms ainda não foi confirmada.")
        except providers.ProviderError as exc:
            item["reasons"].append(provider_reason("Não foi possível conferir ou atribuir o usuário de sistema", exc))

        try:
            senders = real_connected(providers.senders("meta", cfg, waba))
            item["connected"] = bool(senders)
            if not senders:
                item["reasons"].append("Nenhum número real CONNECTED foi confirmado.")
        except providers.ProviderError as exc:
            item["reasons"].append(provider_reason("Números indisponíveis pela API", exc))
            continue
        item["ready"] = bool(item["shared"] and item["assigned"] and item["connected"])
        if actor_id is None or not item["ready"]:
            continue
        existing = rows(db, """
            SELECT id,archived_at FROM central_bms.accounts WHERE provider='meta' AND external_id=:id
        """, id=waba)
        if existing and existing[0]["archived_at"]:
            item["reasons"].append("Cadastro arquivado na Central foi preservado.")
            continue
        account_id = upsert_account(db, "meta", waba, item["name"] or waba)
        for sender in senders:
            upsert_sender(db, account_id, "meta", sender)
        item["account_id"] = account_id
        item["imported"] = not existing
        if item["imported"]:
            event(db, actor_id, "ACCOUNT_IMPORTED_ARGOS", account_id)
    return output
