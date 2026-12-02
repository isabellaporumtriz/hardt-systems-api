"""Administrative Domain Only V1 API."""
from hashlib import sha256
from http.client import IncompleteRead
import json
from pathlib import Path
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.argos.domain_binding import BUCKET, BindingError, attach_binding, inspect_binding
from app.argos.domain_inventory_cloudflare_v2 import (
    collect_publication_inventory, list_publication_zones, publication_zone,
)
from app.argos.domain_root_management import record_root_event, reservation_roots, root_states
from app.argos.domain_only import (
    MAX_HTML, DomainOnlyConflict, build_html, check_capacity,
    company_hostname, probe_publication, staged_object_exists, upload_once,
)
from app.argos.domain_pool_v2 import CAPACITY_PER_ROOT, normalize_hostname
from app.argos.domain_reservations_v2 import ALLOWED_ROOTS
from app.argos.domain_slug_v2 import normalize_domain_slug_v2
from app.argos.enterprise_authorization_admin_v2 import grant_enterprise_authorization_v2
from app.argos.enterprise_authorization_v2 import REQUIRED_SCOPE, verify_enterprise_authorization_v2
from app.argos.intake import ArgosIntakeError, extract_pdf_text, is_valid_cnpj, parse_cnpj_card_text
from app.argos.meta_manual import MetaManualError
from app.argos.models import ArgosOperation
from app.argos.sites_storage import ArgosSitesStorageError, get_argos_sites_r2_client
from app.argos.operator_audit import record_operator_action
from app.auth.dependencies import get_current_admin, get_current_argos_domain_operator
from app.core.config import settings
from app.core.database import get_db
from app.users.models import User

router = APIRouter(
    prefix="/admin/argos/domains",
    tags=["Argos Domínios & LPs"],
    dependencies=[Depends(get_current_argos_domain_operator)],
)

POOL_CONFIG = Path(__file__).resolve().parents[2] / "ops/argos_domain_autopilot/config.json"


class Company(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    # Identificação
    cnpj: str = Field(
        min_length=14,
        max_length=18,
        pattern=r"^[0-9./-]+$",
    )
    razao_social: str = Field(
        min_length=2,
        max_length=180,
    )
    nome_fantasia: str = Field(
        default="",
        max_length=180,
    )

    # Registro empresarial
    data_abertura: str = Field(
        default="",
        max_length=30,
    )
    situacao_cadastral: str = Field(
        default="",
        max_length=100,
    )
    cnae_principal: str = Field(
        default="",
        max_length=30,
    )
    atividade_principal: str = Field(
        default="",
        max_length=500,
    )
    natureza_juridica: str = Field(
        default="",
        max_length=300,
    )

    # Endereço
    logradouro: str = Field(
        default="",
        max_length=250,
    )
    numero: str = Field(
        default="",
        max_length=50,
    )
    complemento: str = Field(
        default="",
        max_length=200,
    )
    bairro: str = Field(
        default="",
        max_length=150,
    )
    cidade: str = Field(
        default="",
        max_length=150,
    )
    estado: str = Field(
        default="",
        max_length=10,
    )
    cep: str = Field(
        default="",
        max_length=20,
    )

    # Contato vindo do cartão CNPJ
    email: str = Field(
        default="",
        max_length=254,
    )
    telefone: str = Field(
        default="",
        max_length=100,
    )


class NewPublication(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    id: UUID
    root: str = Field(max_length=253)
    slug: str = Field(max_length=180)
    operation_id: UUID | None = None
    company: Company | None = None
    evidence_reference: str | None = Field(default=None, min_length=8, max_length=500)
    evidence_verified: bool = False
    html: str | None = Field(default=None, min_length=1, max_length=MAX_HTML)
    meta_tag: str | None = Field(default=None, max_length=1024)


def approved_roots():
    roots = set(ALLOWED_ROOTS)
    if POOL_CONFIG.is_file():
        config = json.loads(POOL_CONFIG.read_text())
        roots.update(normalize_hostname(root) for root in config["approved_pool_roots"])
    return frozenset(roots)


def lock(db, key):
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 726201))"), {"key": key})


def find(db, publication_id, *, for_update=False):
    query = "SELECT * FROM argos_domain_publications WHERE id = :id"
    if for_update:
        query += " FOR UPDATE"
    return db.execute(text(query), {"id": publication_id}).mappings().one_or_none()


def summary(row):
    fields = (
        "id", "operation_id", "root_domain", "hostname", "status",
        "created_at", "published_at", "last_checked_at", "meta_valid",
        "binding_stage", "binding_message", "binding_certificate_observed",
    )
    return {
        **{field: row[field] for field in fields},
        "meta_configured": bool(row["meta_content"]),
        "url": f"https://{row['hostname']}/" if row["status"] == "published" and (not row["meta_content"] or row["meta_valid"] is True) else None,
    }


def inventory(db, root, roots, *, ignore_publication=None, pages_cache=None, expected_zone_id=None, require_active=True):
    try:
        used, collisions = collect_publication_inventory(root, roots, company_hostname, pages_cache=pages_cache, expected_zone_id=expected_zone_id, require_active=require_active)
    except (OSError, IncompleteRead, RuntimeError, ValueError, KeyError) as exc:
        raise HTTPException(503, "Inventário Cloudflare indisponível para este domínio.") from exc
    history = local_hostnames(db, root, ignore_publication=ignore_publication)
    collisions.update(history)
    used.update(host for host in history if company_hostname(host, root))
    return used, collisions


def local_hostnames(db, root, *, ignore_publication=None):
    tables = db.execute(text("""
        SELECT to_regclass('argos_domain_reservations_v2') IS NOT NULL
    """)).scalar_one()
    history = set(db.execute(text("""
        SELECT lower(rtrim(domain, '.')) FROM argos_operations
        WHERE lower(rtrim(domain, '.')) LIKE :suffix
        UNION
        SELECT hostname FROM argos_domain_publications
        WHERE root_domain = :root AND id IS DISTINCT FROM :ignore_publication
    """), {"suffix": "%." + root, "root": root, "ignore_publication": ignore_publication}).scalars())
    if tables:
        history.update(db.execute(text("""
            SELECT hostname FROM argos_domain_reservations_v2 WHERE root_domain = :root
        """), {"root": root}).scalars())
    return history


def require_authorization(db, operation_id):
    operation = db.scalar(select(ArgosOperation).where(ArgosOperation.id == operation_id).with_for_update(read=True))
    if operation is None:
        raise HTTPException(404, "Cadastro empresarial inexistente.")
    db.execute(text("""
        SELECT id FROM argos_v2_enterprise_authorizations
        WHERE operation_id = :id FOR SHARE
    """), {"id": operation_id})
    if not verify_enterprise_authorization_v2(db, operation=operation):
        raise HTTPException(403, "A empresa precisa de autorização empresarial vigente.")
    return operation


@router.get("/inventory")
def get_inventory(db: Session = Depends(get_db)):
    roots = reservation_roots(approved_roots(), root_states(db))
    result = []
    pages_cache = {}
    for root in sorted(roots):
        try:
            occupied, _ = inventory(db, root, roots, pages_cache=pages_cache, expected_zone_id=roots[root])
        except HTTPException as exc:
            result.append({"root": root, "capacity": CAPACITY_PER_ROOT, "error": exc.detail})
            continue
        result.append({
            "root": root, "capacity": CAPACITY_PER_ROOT, "occupied": len(occupied),
            "available": max(0, CAPACITY_PER_ROOT - len(occupied)), "hostnames": sorted(occupied),
        })
    return result


class RootEvidence(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    reference: str = Field(min_length=8, max_length=500)


class RootApproval(BaseModel):
    verified: bool
    evidence_reference: str


def normalize_root(root):
    try:
        return normalize_hostname(root)
    except ValueError as exc:
        raise HTTPException(422, "Domínio-raiz inválido.") from exc


def read_zone(root):
    try:
        return publication_zone(root)
    except (OSError, IncompleteRead, RuntimeError, ValueError, KeyError) as exc:
        raise HTTPException(503, "Não foi possível confirmar a zona na Cloudflare.") from exc


@router.get("/roots", dependencies=[Depends(get_current_admin)])
def list_roots(db: Session = Depends(get_db)):
    try:
        zones = list_publication_zones()
    except (OSError, IncompleteRead, RuntimeError, ValueError, KeyError) as exc:
        raise HTTPException(503, "Não foi possível listar todas as zonas da Cloudflare.") from exc
    states = root_states(db)
    roots = reservation_roots(approved_roots(), states)
    rows = []
    for zone in zones:
        root = zone["name"]
        state = states.get(root)
        zone_matches = root in roots and (roots[root] is None or roots[root] == zone["id"])
        rows.append({
            "root": root, "zone_status": zone.get("status"),
            "authorization": "enabled" if zone_matches else (state["action"] if state and state["action"] != "enable" else "pending"),
            "accepts_reservations": zone_matches and zone.get("status") == "active",
            "evidence_reference": state["evidence_reference"] if state and state["zone_id"] == zone["id"] else None,
        })
    return sorted(rows, key=lambda row: row["root"])


@router.get("/roots/{root}/capacity", dependencies=[Depends(get_current_admin)])
def inspect_root_capacity(root: str, db: Session = Depends(get_db)):
    root = normalize_root(root)
    occupied, _ = inventory(db, root, {root}, require_active=False)
    return {"occupied": len(occupied), "available": max(0, CAPACITY_PER_ROOT - len(occupied)), "capacity": CAPACITY_PER_ROOT}


@router.put("/roots/{root}/evidence")
def add_root_evidence(root: str, data: RootEvidence, db: Session = Depends(get_db), admin: User = Depends(get_current_admin)):
    root = normalize_root(root)
    lock(db, root)
    zone = read_zone(root)
    state = root_states(db).get(root)
    enabled = reservation_roots(approved_roots(), {root: state} if state else {})
    if root in enabled and enabled[root] in (None, zone["id"]):
        raise HTTPException(409, "Desabilite novas reservas antes de substituir a evidência.")
    record_root_event(db, root, "evidence", data.reference, zone["id"], admin.id)
    db.commit()
    return {"authorization": "evidence"}


@router.put("/roots/{root}/enable")
def enable_root(root: str, data: RootApproval, db: Session = Depends(get_db), admin: User = Depends(get_current_admin)):
    root = normalize_root(root)
    lock(db, root)
    state = root_states(db).get(root)
    if not data.verified or not state or not state["evidence_reference"] or state["evidence_reference"] != data.evidence_reference:
        raise HTTPException(409, "Registre e confira a evidência atual antes de habilitar.")
    zone = read_zone(root)
    if zone["id"] != state["zone_id"] or zone.get("status") != "active":
        raise HTTPException(409, "A zona mudou ou não está ativa. Confira a autorização.")
    if state["action"] != "enable":
        record_root_event(db, root, "enable", state["evidence_reference"], zone["id"], admin.id)
        db.commit()
    return {"authorization": "enabled"}


@router.put("/roots/{root}/disable")
def disable_root(root: str, db: Session = Depends(get_db), admin: User = Depends(get_current_admin)):
    root = normalize_root(root)
    lock(db, root)
    state = root_states(db).get(root)
    if not state and root not in approved_roots():
        raise HTTPException(404, "Domínio sem configuração de reservas.")
    if not state or state["action"] != "disable":
        record_root_event(db, root, "disable", state["evidence_reference"] if state else None, state["zone_id"] if state else None, admin.id)
        db.commit()
    return {"authorization": "disable"}


AUTHORIZED_COMPANIES = """
    SELECT op.id, op.company_name,
           regexp_replace(auth.cnpj, '[^0-9]', '', 'g') AS cnpj
    FROM argos_operations AS op
    JOIN argos_v2_enterprise_authorizations AS auth ON auth.operation_id = op.id
    WHERE auth.revoked_at IS NULL AND auth.scope = :scope
      AND auth.authorized_at IS NOT NULL
      AND auth.authorized_by_user_id = op.created_by_user_id
      AND trim(auth.evidence_reference) <> ''
      AND regexp_replace(coalesce(op.company_data->>'cnpj', ''), '[^0-9]', '', 'g')
          = regexp_replace(auth.cnpj, '[^0-9]', '', 'g')
"""


def normalize_company_cnpj(value):
    if not is_valid_cnpj(value):
        raise HTTPException(422, "CNPJ inválido.")
    return "".join(char for char in value if char.isdigit())


def existing_company_authorization(db, cnpj):
    company = db.execute(text(AUTHORIZED_COMPANIES + """
        AND regexp_replace(auth.cnpj, '[^0-9]', '', 'g') = :cnpj
        ORDER BY auth.authorized_at DESC, op.id
        LIMIT 1
    """), {"scope": REQUIRED_SCOPE, "cnpj": cnpj}).mappings().one_or_none()
    if company:
        return "authorized", company
    has_history = db.execute(text("""
        SELECT 1 FROM argos_v2_enterprise_authorizations
        WHERE regexp_replace(cnpj, '[^0-9]', '', 'g') = :cnpj LIMIT 1
    """), {"cnpj": cnpj}).scalar()
    return ("requires_review" if has_history else "missing"), None


@router.get("/companies")
def companies(db: Session = Depends(get_db)):
    rows = db.execute(text(AUTHORIZED_COMPANIES + " ORDER BY op.company_name"),
                      {"scope": REQUIRED_SCOPE}).mappings()
    return [dict(row) for row in rows]


class CompanyLookup(BaseModel):
    cnpj: str = Field(min_length=14, max_length=18, pattern=r"^[0-9./-]+$")


@router.post("/companies/lookup")
def lookup_company(data: CompanyLookup, db: Session = Depends(get_db)):
    status, company = existing_company_authorization(db, normalize_company_cnpj(data.cnpj))
    return {"status": status, "company": dict(company) if company else None}


@router.post("/cnpj/preview", status_code=200)
def preview_cnpj(file: UploadFile = File(...)):
    content = file.file.read(5_000_001)
    if len(content) > 5_000_000:
        raise HTTPException(413, "O PDF deve ter até 5 MB.")
    try:
        fields = parse_cnpj_card_text(extract_pdf_text(content))
    except ArgosIntakeError as exc:
        raise HTTPException(422, "Não foi possível ler o cartão CNPJ em PDF.") from exc
    if not is_valid_cnpj(fields["cnpj"] or ""):
        raise HTTPException(422, "Nenhum CNPJ válido foi localizado no PDF.")
    return {key: fields.get(key) or "" for key in Company.model_fields}


@router.get("/publications")
def history(db: Session = Depends(get_db)):
    rows = db.execute(text("""
        SELECT * FROM argos_domain_publications ORDER BY created_at DESC, id DESC
    """)).mappings()
    return [summary(row) for row in rows]


def company_for_publication(db, data, admin):
    operation_id = data.operation_id
    if operation_id is None:
        if not data.company:
            raise HTTPException(422, "Informe o CNPJ da empresa.")
        cnpj = normalize_company_cnpj(data.company.cnpj)
        lock(db, "enterprise:" + cnpj)
        status, authorization = existing_company_authorization(db, cnpj)
        if status == "requires_review":
            raise HTTPException(409, "Há um histórico de autorização sem vigência para esse CNPJ. Revise o cadastro antes de reservar.")
        if authorization:
            operation_id = authorization["id"]
        else:
            if not (admin.is_admin or (
                admin.can_operate_argos_domains and admin.can_register_argos_enterprise_authorizations
            )):
                raise HTTPException(403, "A reserva requer autorização empresarial registrada por um usuário habilitado.")
            if not data.evidence_reference or not data.evidence_verified:
                raise HTTPException(422, "Confirme os dados empresariais e a evidência de autorização.")
            company = {**data.company.model_dump(), "cnpj": cnpj}
            operation = ArgosOperation(
                company_name=company["razao_social"], client_slug=f"domain-only-{data.id}",
                status="domain_only", current_step="DOMAIN_ONLY", company_data=company,
                created_by_user_id=admin.id,
            )
            db.add(operation)
            db.flush()
            authorization_id = grant_enterprise_authorization_v2(
                db, operation=operation, admin_user_id=admin.id,
                evidence_reference=data.evidence_reference, evidence_verified=data.evidence_verified,
            )
            record_operator_action(db, admin, "ENTERPRISE_AUTHORIZATION_REGISTERED", authorization_id)
            return operation, company

    operation = require_authorization(db, operation_id)
    return operation, {
        **operation.company_data,
        "razao_social": operation.company_data.get("razao_social") or operation.company_name,
        "cnpj": operation.company_data["cnpj"],
    }


@router.post("/publications", status_code=201)
def reserve(data: NewPublication, db: Session = Depends(get_db), admin: User = Depends(get_current_argos_domain_operator)):
    try:
        root = normalize_hostname(data.root)
        hostname = f"{normalize_domain_slug_v2(data.slug)}.{root}"
    except ValueError as exc:
        raise HTTPException(422, "Domínio-raiz ou subdomínio inválido.") from exc
    if len(hostname) > 253 or not company_hostname(hostname, root):
        raise HTTPException(422, "Escolha um domínio aprovado e um subdomínio empresarial.")

    request_hash = sha256(data.model_dump_json().encode()).hexdigest()
    lock(db, f"publication:{data.id}")
    existing = find(db, data.id)
    if existing:
        if existing["request_hash"] != request_hash:
            raise HTTPException(409, "Esta solicitação já foi usada com outros dados.")
        require_authorization(db, existing["operation_id"])
        return summary(existing)

    lock(db, root)
    roots = reservation_roots(approved_roots(), root_states(db))
    if root not in roots:
        raise HTTPException(422, "Domínio-raiz sem autorização para novas reservas.")
    occupied, collisions = inventory(db, root, roots, expected_zone_id=roots[root])
    try:
        check_capacity(hostname, occupied, collisions)
    except DomainOnlyConflict as exc:
        raise HTTPException(409, str(exc)) from exc

    operation, company = company_for_publication(db, data, admin)

    try:
        html, meta = build_html(company, data.html, data.meta_tag, data.id)
    except (ValueError, MetaManualError) as exc:
        raise HTTPException(422, "HTML ou metatag inválidos. Confira os campos de publicação.") from exc
    row = db.execute(text("""
        INSERT INTO argos_domain_publications
            (id, operation_id, root_domain, hostname, request_hash, html, meta_content, root_zone_id)
        VALUES (:id, :operation, :root, :hostname, :digest, :html, :meta, :zone)
        RETURNING *
    """), {
        "id": data.id, "operation": operation.id, "root": root, "hostname": hostname,
        "digest": request_hash, "html": html, "meta": meta, "zone": roots[root],
    }).mappings().one()
    record_operator_action(db, admin, "DOMAIN_RESERVED", data.id)
    db.commit()
    return summary(row)


def load_for_action(db, publication_id):
    row = find(db, publication_id, for_update=True)
    if row is None:
        raise HTTPException(404, "Publicação inexistente.")
    require_authorization(db, row["operation_id"])
    if not company_hostname(row["hostname"], row["root_domain"]):
        raise HTTPException(409, "Destino fora do inventário aprovado.")
    return row


PROGRESS_MESSAGES = {
    "binding_pending": "O hostname ainda não foi vinculado. Use Retomar publicação.",
    "certificate_pending": "Custom Domain vinculado. A Cloudflare ainda não informou o certificado.",
    "dns_pending": "O hostname ainda não retornou um endereço público seguro no DNS.",
    "tls_pending": "O DNS respondeu, mas o certificado TLS do hostname ainda não pôde ser validado.",
    "http_error": "O hostname respondeu por HTTPS, mas o Worker ainda não retornou HTTP 200.",
    "https_pending": "O DNS respondeu, mas a conexão HTTPS com o hostname ainda falhou.",
    "content_mismatch": "O HTML público difere do conteúdo empresarial armazenado.",
    "meta_mismatch": "A metatag exata não foi encontrada no HTML público.",
    "verified": "HTTPS e conteúdo empresarial confirmados.",
}


def save_progress(db, row, stage, *, message=None, certificate=None, meta_valid=None):
    verified = stage == "verified"
    status = "published" if verified else ("reserved" if row["status"] == "reserved" else "pending_https")
    updated = db.execute(text("""
        UPDATE argos_domain_publications
        SET status = :status, binding_stage = :stage, binding_message = :message,
            binding_certificate_observed = :certificate, meta_valid = :meta,
            last_checked_at = now(),
            published_at = CASE WHEN :verified THEN coalesce(published_at, now()) ELSE published_at END
        WHERE id = :id RETURNING *
    """), {
        "id": row["id"], "status": status, "stage": stage, "message": message or PROGRESS_MESSAGES.get(stage),
        "certificate": certificate, "meta": meta_valid, "verified": verified,
    }).mappings().one()
    db.commit()
    return summary(updated)


def check_bound_page(db, row, domain):
    if not domain:
        return save_progress(db, row, "binding_pending")
    certificate = bool(domain.get("cert_id"))
    stage, meta_valid = probe_publication(row)
    if stage in {"https_pending", "tls_pending"} and not certificate:
        stage = "certificate_pending"
    return save_progress(db, row, stage, certificate=certificate, meta_valid=meta_valid)


@router.post("/publications/{publication_id}/publish")
def publish(publication_id: UUID, db: Session = Depends(get_db),
            actor: User = Depends(get_current_argos_domain_operator)):
    row = load_for_action(db, publication_id)
    if row["status"] == "published":
        return summary(row)
    record_operator_action(db, actor, "DOMAIN_PUBLISH_REQUESTED", publication_id)
    root = row["root_domain"]
    lock(db, root)
    roots = reservation_roots(approved_roots(), root_states(db))
    if root not in roots or (roots[root] and row["root_zone_id"] and roots[root] != row["root_zone_id"]):
        return save_progress(db, row, "conflict", message="A raiz não está autorizada para novos vínculos.")
    publication = {**row, "root_zone_id": row["root_zone_id"] or roots[root]}
    try:
        if settings.argos_sites_r2_bucket != BUCKET:
            raise BindingError("conflict", "O bucket R2 configurado difere do bucket do Worker de sites.")
        client = get_argos_sites_r2_client()
        staged = staged_object_exists(client, BUCKET, row)
        target = inspect_binding(publication, allow_existing=staged)
        if not staged:
            # The Cloudflare probe above checks DNS, Pages, Custom Domains and Routes.
            # Also verify persistent reservations before touching R2.
            if row["hostname"] in local_hostnames(db, root, ignore_publication=publication_id):
                raise DomainOnlyConflict("O destino consta no inventário ou já possui uma reserva.")
            upload_once(client, BUCKET, row)
        if row["status"] == "reserved" or not row["root_zone_id"]:
            row = db.execute(text("""
                UPDATE argos_domain_publications
                SET status = 'pending_https', root_zone_id = :zone WHERE id = :id RETURNING *
            """), {"id": publication_id, "zone": target.zone}).mappings().one()
        if not target.existing:
            # Repeat the preflight immediately before the external write.
            target = inspect_binding({**publication, "root_zone_id": target.zone}, allow_existing=False)
        domain = attach_binding(target)
    except BindingError as exc:
        return save_progress(db, row, exc.stage, message=str(exc))
    except DomainOnlyConflict as exc:
        return save_progress(db, row, "conflict", message=str(exc))
    except (ArgosSitesStorageError, ClientError, BotoCoreError):
        return save_progress(db, row, "retry", message="O armazenamento R2 não confirmou o HTML. Tente novamente.")
    return check_bound_page(db, row, domain)


@router.post("/publications/{publication_id}/revalidate")
def revalidate(publication_id: UUID, db: Session = Depends(get_db),
               actor: User = Depends(get_current_argos_domain_operator)):
    row = load_for_action(db, publication_id)
    if row["status"] == "reserved":
        raise HTTPException(409, "Prepare o HTML antes de validar HTTPS.")
    record_operator_action(db, actor, "DOMAIN_REVALIDATION_REQUESTED", publication_id)
    try:
        target = inspect_binding(row, allow_existing=True, check_dns=False)
    except BindingError as exc:
        return save_progress(db, row, exc.stage, message=str(exc))
    return check_bound_page(db, row, target.existing)
