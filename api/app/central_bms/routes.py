"""Administrator-only Central de BMs API."""
import csv
import io
import json
import re
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, HttpUrl
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.argos.fleet_registry import business_targets, registered_profile_ref
from app.auth.dependencies import get_current_admin
from app.core.database import get_db
from app.users.models import User
from . import providers
from .store import config, contacts, event, normalize_phone, rows, run, tier_limit, upsert_account, upsert_sender

router = APIRouter(prefix="/admin/central-bms", tags=["Central de BMs"], dependencies=[Depends(get_current_admin)])
Actor = Annotated[User, Depends(get_current_admin)]
DB = Annotated[Session, Depends(get_db)]
Digits = Annotated[str, Field(pattern=r"^[1-9][0-9]{4,39}$")]
Name = Annotated[str, Field(min_length=1, max_length=150)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AccountInput(Input):
    provider: Literal["meta", "infobip"]
    external_id: Digits | None = None
    name: Name | None = None
    phones: list[str] = Field(default_factory=list, max_length=50)


class ImportInput(Input):
    business_id: Digits | None = None


class AccountPatch(Input):
    name: Name | None = None
    active: bool | None = None
    daily_limit: int | None = Field(default=None, gt=0, le=1_000_000)


class Active(Input):
    active: bool


class Button(Input):
    type: Literal["URL", "QUICK_REPLY"]
    text: Annotated[str, Field(min_length=1, max_length=25)]
    url: HttpUrl | None = None


class Template(Input):
    name: Annotated[str, Field(pattern=r"^[a-z0-9_]{1,100}$")]
    language: Annotated[str, Field(pattern=r"^[a-z]{2,3}(?:_[A-Z]{2})?$")]
    category: Literal["MARKETING", "UTILITY", "AUTHENTICATION"]
    header: str = Field("", max_length=60)
    body: str = Field(min_length=1, max_length=1024)
    footer: str = Field("", max_length=60)
    examples: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(default_factory=list, max_length=20)
    buttons: list[Button] = Field(default_factory=list, max_length=3)


class Campaign(Input):
    name: Name
    template_id: UUID
    accounts: list[UUID] = Field(min_length=1, max_length=250)
    pacing: int = Field(20, ge=1, le=60)
    scheduled_at: AwareDatetime | None = None
    variables: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(default_factory=list, max_length=20)
    csv: str = Field(min_length=1, max_length=2_000_000)


class Block(Input):
    phone: str = Field(max_length=40)
    reason: str = Field("Manual", min_length=1, max_length=150)


def get_account(db, account_id):
    result = rows(db, "SELECT * FROM central_bms.accounts WHERE id=:id AND archived_at IS NULL", id=account_id)
    if not result:
        raise HTTPException(404, "BM indisponível.")
    return result[0]


def service_failure(error):
    return HTTPException(502, str(error))


@router.get("/config")
def status(db: DB):
    cfg = config(db)
    return {"meta": bool(cfg.get("meta_token")), "infobip": bool(cfg.get("infobip_key")),
            "infobip_url": cfg.get("infobip_url"), "heartbeat": cfg.get("heartbeat"),
            "sending_enabled": cfg.get("sending_enabled") == "true"}


@router.get("/accounts")
def accounts(db: DB):
    result = rows(db, """
        SELECT b.*, (SELECT count(*) FROM central_bms.messages m JOIN central_bms.senders n ON n.id=m.sender_id
            WHERE n.account_id=b.id AND m.attempted_at>now()-interval '24 hours'
           ) AS usage
        FROM central_bms.accounts b WHERE b.archived_at IS NULL ORDER BY b.name,b.id
    """)
    senders = rows(db, """
        SELECT n.*, (SELECT count(*) FROM central_bms.messages m WHERE m.sender_id=n.id
            AND m.attempted_at>now()-interval '24 hours'
           ) AS usage
        FROM central_bms.senders n ORDER BY n.phone
    """)
    for bm in result:
        bm["senders"] = [n for n in senders if n["account_id"] == bm["id"]]
        for sender in bm["senders"]:
            tier_cap = tier_limit(sender["tier"])
            manual = bm["daily_limit"]
            sender["limit"] = min(tier_cap, manual) if tier_cap and manual else tier_cap or manual
    return result


def sync(db, bm, extra=()):
    phones = extra
    if bm["provider"] == "infobip":
        phones = set(extra) | set(run(db, """
            SELECT external_id FROM central_bms.senders WHERE account_id=:id
        """, id=bm["id"]).scalars())
    found = providers.senders(bm["provider"], config(db), bm["external_id"], phones)
    for sender in found:
        upsert_sender(db, bm["id"], bm["provider"], sender)
    run(db, """
        UPDATE central_bms.senders SET status=NULL
        WHERE account_id=:id AND NOT (external_id=ANY(:ids))
    """, id=bm["id"], ids=[sender["id"] for sender in found])


def connect_meta(db, waba, override=None):
    data = providers.request("meta", config(db), "GET", f"/{waba}", {"fields": "id,name"})
    if str(data.get("id")) != waba:
        raise providers.ProviderError(502, "identity")
    identifier = upsert_account(db, "meta", waba, override or data.get("name") or waba)
    sync(db, get_account(db, identifier))
    return identifier


@router.post("/accounts", status_code=201)
def connect(body: AccountInput, db: DB, actor: Actor):
    try:
        if body.provider == "meta":
            if body.external_id is None:
                raise HTTPException(422, "Informe o WABA ID.")
            identifier = connect_meta(db, body.external_id, body.name)
        else:
            phones = {normalize_phone(phone) for phone in body.phones}
            if not body.name or not phones or None in phones:
                raise HTTPException(422, "Informe nome e remetentes em formato internacional.")
            if not config(db).get("infobip_key"):
                raise HTTPException(409, "Configure a credencial Infobip no backend.")
            identifier = upsert_account(db, "infobip", body.external_id or str(uuid4()), body.name)
            sync(db, get_account(db, identifier), phones)
    except providers.ProviderError as exc:
        raise service_failure(exc) from None
    event(db, actor.id, "ACCOUNT_CONNECTED", identifier)
    db.commit()
    return {"id": identifier}


@router.post("/accounts/import-meta")
def import_meta(body: ImportInput, db: DB, actor: Actor):
    found, failures = providers.meta_accounts(config(db), body.business_id)
    imported = []
    for item in found:
        try:
            with db.begin_nested():
                identifier = connect_meta(db, str(item["id"]), item.get("name"))
                event(db, actor.id, "ACCOUNT_IMPORTED_META", identifier)
            imported.append(identifier)
        except (providers.ProviderError, HTTPException):
            failures.append({"waba_id": str(item["id"]), "status": "unavailable"})
    db.commit()
    return {"ids": imported, "failures": failures}


def argos_wabas(db):
    result = {}
    matches = rows(db, """
        SELECT a.last_consulted_at,p.profile_id,b.item
        FROM argos_fleet_profiles p JOIN argos_fleet_audits a ON a.id=p.audit_id
        CROSS JOIN LATERAL jsonb_array_elements(p.observation -> 'businesses') b(item)
        WHERE p.observation ->> 'source'='meta_official'
          AND jsonb_typeof(b.item -> 'waba_ids')='array'
        ORDER BY a.last_consulted_at DESC NULLS LAST LIMIT 1000
    """)
    eligible = {}
    for row in matches:
        profile = row["profile_id"]
        if profile not in eligible:
            eligible[profile] = business_targets(db, registered_profile_ref(db, profile))
        bm = row["item"]
        if bm.get("business_id") not in eligible[profile]:
            continue
        for waba in bm["waba_ids"]:
            if isinstance(waba, str) and waba.isascii() and waba.isdigit():
                result.setdefault(waba, {"waba_id": waba, "business_id": bm["business_id"],
                    "name": bm.get("name"), "tier": bm.get("tier"), "observed_at": row["last_consulted_at"]})
    return result


@router.get("/argos")
def from_argos(db: DB):
    return list(argos_wabas(db).values())


@router.post("/argos/{waba}")
def import_argos(waba: Digits, db: DB, actor: Actor):
    if waba not in argos_wabas(db):
        raise HTTPException(404, "WABA sem confirmação ou autorização vigente no Argos.")
    try:
        identifier = connect_meta(db, waba)
    except providers.ProviderError as exc:
        raise service_failure(exc) from None
    event(db, actor.id, "ACCOUNT_IMPORTED_ARGOS", identifier)
    db.commit()
    return {"id": identifier}


@router.patch("/accounts/{account_id}")
def patch_account(account_id: UUID, body: AccountPatch, db: DB, actor: Actor):
    bm = get_account(db, account_id)
    values = {**bm, **body.model_dump(exclude_unset=True, exclude_none=True)}
    if "daily_limit" in body.model_fields_set:
        values["daily_limit"] = body.daily_limit
    run(db, """
        UPDATE central_bms.accounts SET name=:name,active=:active,daily_limit=:daily_limit WHERE id=:id
    """, id=account_id, name=values["name"], active=values["active"], daily_limit=values["daily_limit"])
    event(db, actor.id, "ACCOUNT_UPDATED", account_id)
    db.commit()
    return {"ok": True}


@router.post("/accounts/{account_id}/refresh")
def refresh(account_id: UUID, db: DB, actor: Actor):
    try:
        sync(db, get_account(db, account_id))
    except providers.ProviderError as exc:
        raise service_failure(exc) from None
    event(db, actor.id, "ACCOUNT_REFRESHED", account_id)
    db.commit()
    return {"ok": True}


@router.delete("/accounts/{account_id}")
def archive(account_id: UUID, db: DB, actor: Actor):
    get_account(db, account_id)
    run(db, "UPDATE central_bms.accounts SET active=false,archived_at=now() WHERE id=:id", id=account_id)
    event(db, actor.id, "ACCOUNT_ARCHIVED", account_id)
    db.commit()
    return {"ok": True}


@router.patch("/senders/{sender_id}")
def patch_sender(sender_id: UUID, body: Active, db: DB, actor: Actor):
    result = run(db, """
        UPDATE central_bms.senders SET active=:active WHERE id=:id
          AND (NOT :active OR hold_reason IS NULL) RETURNING id
    """, id=sender_id, active=body.active).scalar_one_or_none()
    if not result:
        raise HTTPException(409, "Remetente indisponível ou com restrição do provedor.")
    event(db, actor.id, "SENDER_RESUMED" if body.active else "SENDER_PAUSED", sender_id)
    db.commit()
    return {"ok": True}


def components(body):
    variables = [int(value) for value in re.findall(r"\{\{([1-9][0-9]*)\}\}", body.body)]
    if (set(variables) != set(range(1, len(body.examples) + 1))
            or any(mark in re.sub(r"\{\{[1-9][0-9]*\}\}", "", body.body) for mark in ("{{", "}}"))
            or any("{{" in value for value in (body.header, body.footer))):
        raise HTTPException(422, "Use variáveis sequenciais {{n}} no corpo com um exemplo para cada variável.")
    parts = []
    if body.header:
        parts.append({"type": "HEADER", "format": "TEXT", "text": body.header})
    content = {"type": "BODY", "text": body.body}
    if body.examples:
        content["example"] = {"body_text": [body.examples]}
    parts.append(content)
    if body.footer:
        parts.append({"type": "FOOTER", "text": body.footer})
    if body.buttons:
        if any((button.type == "URL") != bool(button.url) for button in body.buttons):
            raise HTTPException(422, "Configure a URL somente para botões de link.")
        parts.append({"type": "BUTTONS", "buttons": [
            button.model_dump(mode="json", exclude_none=True) for button in body.buttons
        ]})
    return parts


def queue_template(db, template_id):
    return run(db, """
        INSERT INTO central_bms.approvals (template_id,account_id)
        SELECT :id,id FROM central_bms.accounts WHERE active AND archived_at IS NULL
        ON CONFLICT (template_id,account_id) DO NOTHING
    """, id=template_id).rowcount


@router.get("/templates")
def templates(db: DB):
    result = rows(db, "SELECT id,name,category,language,variable_count FROM central_bms.templates ORDER BY name")
    approvals = rows(db, """
        SELECT a.*,b.name AS account_name FROM central_bms.approvals a
        JOIN central_bms.accounts b ON b.id=a.account_id ORDER BY b.name
    """)
    for tpl in result:
        tpl["approvals"] = [row for row in approvals if row["template_id"] == tpl["id"]]
    return result


@router.post("/templates", status_code=201)
def add_template(body: Template, db: DB, actor: Actor):
    id = uuid4()
    added = run(db, """
        INSERT INTO central_bms.templates VALUES (:id,:name,:language,:category,CAST(:parts AS jsonb),:count)
        ON CONFLICT (name,language) DO NOTHING RETURNING id
    """, id=id, name=body.name, language=body.language, category=body.category,
        parts=json.dumps(components(body)), count=len(body.examples)).scalar_one_or_none()
    if not added:
        raise HTTPException(409, "Já existe template com esse nome e idioma.")
    queued = queue_template(db, id)
    event(db, actor.id, "TEMPLATE_CREATED", id)
    db.commit()
    return {"id": id, "queued": queued}


@router.post("/templates/{template_id}/replicate")
def replicate(template_id: UUID, db: DB, actor: Actor):
    if not run(db, "SELECT 1 FROM central_bms.templates WHERE id=:id", id=template_id).scalar_one_or_none():
        raise HTTPException(404, "Template indisponível.")
    count = queue_template(db, template_id)
    event(db, actor.id, "TEMPLATE_REPLICATED", template_id)
    db.commit()
    return {"queued": count}


@router.post("/templates/{template_id}/refresh")
def refresh_template(template_id: UUID, db: DB, actor: Actor):
    run(db, """
        UPDATE central_bms.approvals SET updated_at=now()-interval '2 minutes'
        WHERE template_id=:id AND status IN ('PENDING','SUBMITTED','IN_REVIEW','UNKNOWN','IN_APPEAL')
    """, id=template_id)
    event(db, actor.id, "TEMPLATE_REFRESH_REQUESTED", template_id)
    db.commit()
    return {"ok": True}


@router.get("/campaigns")
def campaigns(db: DB):
    return rows(db, """
        SELECT c.id,c.name,c.status,c.scheduled_at,c.created_at,
               (SELECT jsonb_object_agg(x.status,x.count) FROM (
                   SELECT status,count(*) count FROM central_bms.messages m WHERE m.campaign_id=c.id GROUP BY status
               ) x) AS totals
        FROM central_bms.campaigns c ORDER BY c.created_at DESC LIMIT 100
    """)


@router.post("/campaigns", status_code=201)
def add_campaign(body: Campaign, db: DB, actor: Actor):
    if config(db).get("sending_enabled") != "true":
        raise HTTPException(409, "Envios ainda desabilitados.")
    count = run(db, "SELECT variable_count FROM central_bms.templates WHERE id=:id",
                id=body.template_id).scalar_one_or_none()
    if count is None or count != len(body.variables):
        raise HTTPException(422, "Confira o template e o número de variáveis.")
    try:
        valid, skipped = contacts(body.csv)
    except (ValueError, IndexError, csv.Error):
        raise HTTPException(422, "CSV inválido. Confira telefone, consentimento e o limite de linhas.") from None
    blocked = set(run(db, "SELECT phone FROM central_bms.opt_out WHERE phone=ANY(:phones)",
                      phones=list(valid)).scalars())
    eligible = run(db, """
        SELECT 1 FROM central_bms.approvals a JOIN central_bms.accounts b ON b.id=a.account_id
        JOIN central_bms.senders n ON n.account_id=b.id
        WHERE a.template_id=:tpl AND b.id=ANY(CAST(:accounts AS uuid[])) AND a.status='APPROVED'
          AND b.active AND b.archived_at IS NULL AND n.active AND n.status='CONNECTED' AND n.hold_reason IS NULL
        LIMIT 1
    """, tpl=body.template_id, accounts=[str(x) for x in body.accounts]).scalar_one_or_none()
    entries = [(phone, values) for phone, values in valid.items() if phone not in blocked]
    if not eligible or not entries:
        raise HTTPException(409, "A campanha precisa de contatos elegíveis e remetente conectado com template aprovado.")
    id = uuid4()
    run(db, """
        INSERT INTO central_bms.campaigns (id,template_id,name,variables,accounts,pacing,scheduled_at)
        VALUES (:id,:template,:name,CAST(:vars AS jsonb),CAST(:accounts AS uuid[]),:pacing,coalesce(:scheduled,now()))
    """, id=id, template=body.template_id, name=body.name, vars=json.dumps(body.variables),
        accounts=[str(x) for x in set(body.accounts)], pacing=body.pacing, scheduled=body.scheduled_at)
    db.execute(text("""
        INSERT INTO central_bms.messages (id,campaign_id,phone,variables)
        VALUES (:id,:campaign,:phone,CAST(:variables AS jsonb))
    """), [{"id": uuid4(), "campaign": id, "phone": phone, "variables": json.dumps(data)}
           for phone, data in entries])
    event(db, actor.id, "CAMPAIGN_CREATED", id)
    db.commit()
    return {"id": id, "queued": len(entries), "ignored": skipped + len(blocked)}


@router.get("/campaigns/{campaign_id}")
def details(campaign_id: UUID, db: DB):
    return rows(db, """
        SELECT n.phone,m.status,m.error,count(*) AS count FROM central_bms.messages m
        LEFT JOIN central_bms.senders n ON n.id=m.sender_id WHERE m.campaign_id=:id
        GROUP BY n.phone,m.status,m.error ORDER BY count DESC LIMIT 100
    """, id=campaign_id)


@router.post("/campaigns/{campaign_id}/{action}")
def control(campaign_id: UUID, action: Literal["pause", "resume", "cancel", "redistribute"], db: DB, actor: Actor):
    before, after = {"pause": (["running"], "paused"), "resume": (["paused"], "running"),
                     "cancel": (["running","paused","restricted"], "canceled"),
                     "redistribute": (["running","paused"], None)}[action]
    found = run(db, """
        UPDATE central_bms.campaigns SET status=coalesce(:after,status)
        WHERE id=:id AND status=ANY(:before) RETURNING id
    """, id=campaign_id, before=before, after=after).scalar_one_or_none()
    if not found:
        raise HTTPException(409, "Ação indisponível no estado atual da campanha.")
    if action == "cancel":
        run(db, "UPDATE central_bms.messages SET status='canceled' WHERE campaign_id=:id AND status='queued'", id=campaign_id)
    if action == "redistribute":
        run(db, "UPDATE central_bms.messages SET sender_id=NULL WHERE campaign_id=:id AND status='queued'", id=campaign_id)
    event(db, actor.id, f"CAMPAIGN_{action.upper()}", campaign_id)
    db.commit()
    return {"ok": True}


def csv_cell(value):
    value = str(value or "")
    return "'" + value if re.match(r"^\s*[+@=-]|^[\r\n\t]", value) else value


@router.get("/campaigns/{campaign_id}/report.csv")
def report(campaign_id: UUID, db: DB):
    data = rows(db, """
        SELECT m.phone,n.phone AS sender,m.status,m.error,m.attempted_at FROM central_bms.messages m
        LEFT JOIN central_bms.senders n ON n.id=m.sender_id WHERE m.campaign_id=:id ORDER BY m.id
    """, id=campaign_id)
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(["Telefone", "Remetente", "Status", "Erro", "Tentativa"])
    writer.writerows([csv_cell(value) for value in row.values()] for row in data)
    return StreamingResponse(iter(["\ufeff" + buffer.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="central-{campaign_id}.csv"'})


@router.get("/opt-out")
def exclusions(db: DB):
    return rows(db, "SELECT * FROM central_bms.opt_out ORDER BY created_at DESC LIMIT 500")


@router.post("/opt-out")
def exclude(body: Block, db: DB, actor: Actor):
    phone = normalize_phone(body.phone)
    if not phone:
        raise HTTPException(422, "Telefone inválido.")
    run(db, "INSERT INTO central_bms.opt_out (phone,reason) VALUES (:phone,:reason) ON CONFLICT DO NOTHING",
        phone=phone, reason=body.reason)
    event(db, actor.id, "OPT_OUT_ADDED", phone)
    db.commit()
    return {"ok": True}
