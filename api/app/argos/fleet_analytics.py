"""Read-only fleet evidence and reporting. This module never invokes legacy jobs."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.argos.operator_audit import record_operator_action
from app.argos.fleet_registry import business_targets, registered_profile_ref, registry_businesses
from app.argos.worker_routes import require_worker_token
from app.auth.dependencies import get_current_admin, get_current_argos_domain_operator
from app.core.database import get_db
from app.users.models import User

admin_router = APIRouter(
    prefix="/admin/argos/fleet", dependencies=[Depends(get_current_argos_domain_operator)],
)
class WorkerEvidenceRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def validated(request: Request):
            try:
                return await handler(request)
            except RequestValidationError:
                raise HTTPException(422, "Formato de evidência inválido.") from None

        return validated


worker_router = APIRouter(
    prefix="/argos-fleet-worker", dependencies=[Depends(require_worker_token)],
    route_class=WorkerEvidenceRoute,
)

ProfileID = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")]
BusinessID = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,39}$")]


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")


PLANNING_CAPACITY = 2
TIERS = {"TIER_50": 50, "TIER_250": 250, "TIER_2K": 2000,
         "TIER_10K": 10000, "TIER_100K": 100000, "TIER_UNLIMITED": "unlimited"}
Tier = Literal["TIER_50", "TIER_250", "TIER_2K", "TIER_10K", "TIER_100K",
               "TIER_UNLIMITED", "UNTIERED", "UNKNOWN"]


class ProfileMetadata(Evidence):
    profile_id: ProfileID
    name: str | None = Field(None, max_length=250)
    group_id: ProfileID
    group_name: str | None = Field(None, max_length=250)


class Inventory(Evidence):
    source: Literal["adspower_local_api"]
    profile_ids: list[ProfileID] = Field(max_length=50000)
    profiles: list[ProfileMetadata] = Field(default_factory=list, max_length=50000)
    reconcile_registry: bool = False

    @model_validator(mode="after")
    def validate_profiles(self):
        ids = [profile.profile_id for profile in self.profiles]
        if ids and (len(ids) != len(set(ids)) or set(ids) != set(self.profile_ids)):
            raise ValueError("Metadados divergem dos IDs do inventário.")
        return self


class Business(Evidence):
    business_id: BusinessID
    name: str | None = Field(None, max_length=250)
    tier: Tier = "UNKNOWN"
    waba_ids: list[BusinessID] | None = Field(None, max_length=500)
    account_status: Literal["restricted", "unavailable", "active", "unknown"] = "unknown"
    verification: Literal["verified", "pending", "not_verified", "unknown"] = "unknown"
    waba_status: Literal["active", "restricted", "unavailable", "unknown"] = "unknown"
    messaging_limit: Annotated[int, Field(ge=0, strict=True)] | Literal["unlimited"] | None = None


class VerifiedEvidence(Evidence):
    profile_id: ProfileID
    business_id: BusinessID
    observed_at: AwareDatetime
    source: Literal["meta_business_suite", "whatsapp_manager"]
    reference: str = Field(min_length=3, max_length=250, pattern=r"^\S(?:.*\S)?$")
    tier: Tier = "UNKNOWN"
    verification: Literal["verified", "pending", "not_verified", "unknown"] = "unknown"

    @model_validator(mode="after")
    def validate_observation(self):
        if self.observed_at > datetime.now(timezone.utc):
            raise ValueError("A conferência não pode estar no futuro.")
        if self.tier == "UNKNOWN" and self.verification == "unknown":
            raise ValueError("Informe ao menos um dado efetivamente verificado.")
        return self


def snapshot_registry(db, profile_id, observed_at):
    ref = registered_profile_ref(db, profile_id)
    items = registry_businesses(db, ref)
    eligible = [item["business_id"] for item in items if item["status"] == "REGISTERED"]
    evidence = {}
    if eligible:
        rows = db.execute(text("""
            SELECT DISTINCT ON (business_id) business_id, payload, observed_at, reviewed_by
            FROM argos_fleet_meta_evidence
            WHERE profile_id = :profile_id AND business_id = ANY(:eligible)
            ORDER BY business_id, observed_at DESC, recorded_at DESC, id DESC
        """), {"profile_id": profile_id, "eligible": eligible}).mappings()
        for row in rows:
            evidence[row["business_id"]] = {
                **row["payload"], "origin": "META_VERIFIED_EVIDENCE",
                "observed_at": row["observed_at"].isoformat(), "reviewed_by": str(row["reviewed_by"]),
            }
    return {"source": "AR_GO_REGISTRY", "observed_at": observed_at.isoformat(), "matched": ref is not None,
            "businesses": [{**item, "evidence": evidence.get(item["business_id"])} for item in items]}


class Observation(Evidence):
    source: Literal["meta_official", "argos_registry"]
    consulted_at: AwareDatetime
    access: Literal["accessible", "restricted", "unavailable", "unknown"]
    businesses_complete: bool = False
    confirmed_bm_capacity: int | None = Field(default=None, ge=0, strict=True)
    coverage_issue: Literal["unmapped_profile", "no_authorized_targets", "partial_source",
                            "credential_missing", "temporary_failure"] | None = None
    queries_succeeded: int = Field(0, ge=0, le=500)
    queries_unavailable: int = Field(0, ge=0, le=500)
    authentication_failures: int = Field(0, ge=0, le=500)
    businesses: list[Business] = Field(default_factory=list, max_length=500)

    @model_validator(mode="after")
    def validate_evidence(self):
        if self.source == "argos_registry" and (
            self.access != "unknown" or self.coverage_issue not in {"unmapped_profile", "no_authorized_targets", "credential_missing", "temporary_failure"}
        ):
            raise ValueError("O cadastro Argos só informa lacunas de cobertura.")
        if self.businesses_complete and self.coverage_issue is not None:
            raise ValueError("Cobertura completa não pode ter uma pendência.")
        if self.consulted_at > datetime.now(timezone.utc):
            raise ValueError("A data da consulta não pode estar no futuro.")
        if self.access != "accessible" and (
            self.businesses or self.businesses_complete or self.confirmed_bm_capacity is not None
        ):
            raise ValueError("A consulta sem acesso não pode confirmar dados empresariais.")
        if len({business.business_id for business in self.businesses}) != len(self.businesses):
            raise ValueError("Envie cada Business ID uma vez por perfil.")
        return self


def consensus(values, unknown):
    known = {value for value in values if value != unknown}
    return next(iter(known)) if len(known) == 1 else unknown


def summarize(profiles):
    analyzed = [profile for profile in profiles if profile["observation"] is not None]
    access = Counter()
    distribution = Counter()
    by_business = defaultdict(list)
    confirmed = []
    profile_coverage = []
    for profile in analyzed:
        observation = profile["observation"]
        access[observation["access"]] += 1
        businesses = observation["businesses"]
        complete = observation["businesses_complete"]
        distribution[str(len(businesses)) if complete else "unknown"] += 1
        profile_coverage.append({
            **profile.get("profile_metadata", {}),
            "profile_id": profile["profile_id"],
            "businesses": businesses,
            "consulted_at": observation.get("consulted_at"),
            "theoretical_slots": max(0, PLANNING_CAPACITY - len(businesses)) if complete else None,
            "confirmed_businesses": len(businesses) if businesses or complete else None,
            "complete": complete,
            "issue": observation.get("coverage_issue"),
            "access": observation["access"],
        })
        if observation["confirmed_bm_capacity"] is not None:
            confirmed.append(observation["confirmed_bm_capacity"])
        for business in businesses:
            by_business[business["business_id"]].append({**business, "consulted_at": observation.get("consulted_at")})

    profile_coverage.extend({
        **profile.get("profile_metadata", {}),
        "profile_id": profile["profile_id"], "confirmed_businesses": None,
        "businesses": [], "consulted_at": None, "theoretical_slots": None,
        "complete": False, "issue": "pending", "access": "unknown",
    } for profile in profiles if profile["observation"] is None)
    businesses = [
        {
            "business_id": business_id,
            "name": consensus((item.get("name") for item in sightings), None),
            "consulted_at": max((item["consulted_at"] for item in sightings if item["consulted_at"]), default=None),
            "tier": consensus((item.get("tier", "UNKNOWN") for item in sightings), "UNKNOWN"),
            "account_status": consensus((item.get("account_status", "unknown") for item in sightings), "unknown"),
            "verification": consensus((item["verification"] for item in sightings), "unknown"),
            "waba_status": consensus((item["waba_status"] for item in sightings), "unknown"),
            "messaging_limit": consensus((item["messaging_limit"] for item in sightings), None),
        }
        for business_id, sightings in sorted(by_business.items())
    ]
    complete_count = sum(item["complete"] for item in profile_coverage)
    snapshots = {p["profile_id"]: p.get("registry_snapshot") for p in profiles}
    registered = defaultdict(set)
    visual_tiers = defaultdict(set)
    for profile in profile_coverage:
        snapshot = snapshots[profile["profile_id"]]
        profile["registry"] = snapshot
        if snapshot:
            for item in snapshot["businesses"]:
                registered[item["business_id"]].add(item["status"])
                if item.get("evidence") and item["evidence"]["tier"] != "UNKNOWN":
                    visual_tiers[item["business_id"]].add(item["evidence"]["tier"])
    sale_count = sum("SOLD" in states for states in registered.values())
    discarded_count = sum("DISCARDED" in states and "SOLD" not in states for states in registered.values())
    confirmed_visual = Counter(
        next(iter(values)) for business_id, values in visual_tiers.items()
        if len(values) == 1 and registered[business_id] == {"REGISTERED"}
    )
    declarations = Counter(p["group_name"] for p in profile_coverage if p.get("group_name"))
    return {
        "registry_profiles": sum(value is not None for value in snapshots.values()),
        "registry_matched_profiles": sum(bool(value and value.get("matched")) for value in snapshots.values()),
        "registered_businesses": len(registered) - sale_count - discarded_count,
        "sold_businesses": sale_count,
        "discarded_businesses": discarded_count,
        "visual_tiers": dict(confirmed_visual),
        "operational_declarations": dict(declarations),
        "complete_profiles": complete_count,
        "incomplete_profiles": len(profiles) - complete_count,
        "theoretical_slots": sum(item["theoretical_slots"] or 0 for item in profile_coverage) if complete_count else None,
        "above_planning_capacity": sum(item["complete"] and item["confirmed_businesses"] > PLANNING_CAPACITY for item in profile_coverage),
        "tiers": dict(Counter(item["tier"] for item in businesses)),
        "restricted_businesses": sum(item["account_status"] == "restricted" or item["waba_status"] == "restricted" for item in businesses),
        "queries_succeeded": sum(p["observation"].get("queries_succeeded", 0) for p in analyzed),
        "queries_unavailable": sum(p["observation"].get("queries_unavailable", 0) for p in analyzed),
        "authentication_failures": sum(p["observation"].get("authentication_failures", 0) for p in analyzed),
        "total_profiles": len(profiles),
        "analyzed_profiles": len(analyzed),
        "distinct_businesses": len(businesses),
        "businesses_per_profile": dict(distribution),
        "access": dict(access),
        "verification": dict(Counter(item["verification"] for item in businesses)),
        "waba_status": dict(Counter(item["waba_status"] for item in businesses)),
        "messaging_limits": dict(Counter(
            str(item["messaging_limit"]) if item["messaging_limit"] is not None else "unknown"
            for item in businesses
        )),
        "theoretical_capacity": PLANNING_CAPACITY * len(profiles),
        "confirmed_capacity": sum(confirmed) if confirmed else None,
        "confirmed_capacity_profiles": len(confirmed),
        "businesses": businesses,
        "profile_coverage": profile_coverage,
    }


def audit_row(db, audit_id, *, lock=False):
    query = "SELECT id, started_at, inventory_at, last_consulted_at, completed_at FROM argos_fleet_audits WHERE id = :audit_id"
    if lock:
        query += " FOR UPDATE"
    row = db.execute(text(query), {"audit_id": audit_id}).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, "Auditoria não encontrada.")
    return dict(row)


def audit_profiles(db, audit_id):
    return db.execute(text("""
        SELECT profile_id, observation, profile_metadata, registry_snapshot FROM argos_fleet_profiles
        WHERE audit_id = :audit_id ORDER BY profile_id
    """), {"audit_id": audit_id}).mappings().all()


@admin_router.post("/audits", status_code=201)
def start_audit(db: Session = Depends(get_db), actor: User = Depends(get_current_argos_domain_operator)):
    db.execute(text("SELECT pg_advisory_xact_lock(85179022)"))
    if db.execute(text("SELECT EXISTS (SELECT 1 FROM argos_fleet_audits WHERE completed_at IS NULL)")).scalar_one():
        raise HTTPException(409, "Já existe uma auditoria da frota em andamento.")
    audit_id = db.execute(text("""
        INSERT INTO argos_fleet_audits (id) VALUES (:id)
        ON CONFLICT ((true)) WHERE inventory_at IS NULL DO NOTHING
        RETURNING id
    """), {"id": uuid4()}).scalar_one_or_none()
    if audit_id is None:
        raise HTTPException(409, "Já existe uma auditoria aguardando o inventário AdsPower.")
    record_operator_action(db, actor, "FLEET_AUDIT_REQUESTED", audit_id)
    db.commit()
    return {"id": audit_id}


@admin_router.get("/audits")
def list_audits(
    db: Session = Depends(get_db), offset: int = Query(0, ge=0),
):
    rows = db.execute(text("""
        SELECT a.*, counts.total_profiles, counts.analyzed_profiles
        FROM argos_fleet_audits a
        CROSS JOIN LATERAL (
            SELECT count(*) AS total_profiles, count(observation) AS analyzed_profiles
            FROM argos_fleet_profiles p WHERE p.audit_id = a.id
        ) counts
        ORDER BY a.started_at DESC, a.id DESC LIMIT 25 OFFSET :offset
    """), {"offset": offset}).mappings()
    return [dict(row) for row in rows]


@admin_router.get("/audits/{audit_id}")
def read_audit(audit_id: UUID, db: Session = Depends(get_db)):
    audit = audit_row(db, audit_id, lock=True)
    profiles = audit_profiles(db, audit_id)
    report = summarize(profiles)
    previous = db.execute(text("""
        SELECT id FROM argos_fleet_audits
        WHERE started_at < :started_at AND completed_at IS NOT NULL
        ORDER BY started_at DESC, id DESC LIMIT 1
    """), {"started_at": audit["started_at"]}).scalar_one_or_none()
    if previous is not None and audit["inventory_at"] is not None:
        previous_profiles = audit_profiles(db, previous)
        before = {p["profile_id"] for p in previous_profiles}
        current = {p["profile_id"] for p in profiles}
        report["comparison"] = {
            "previous_audit_id": previous,
            "new_profiles": sorted(current - before),
            "not_visible_profiles": sorted(before - current),
        }
    else:
        report["comparison"] = None
    report["tier_changes"] = tier_changes(db, audit, report)
    report["worker_online"] = db.execute(text("""
        SELECT EXISTS (SELECT 1 FROM argos_fleet_worker_heartbeat
                       WHERE seen_at > now() - interval '90 seconds')
    """)).scalar_one()
    if audit["inventory_at"] is None:
        report.update(total_profiles=None, theoretical_capacity=None)
    return {**audit, **report}


def tier_changes(db, audit, report):
    current = {item["business_id"]: item for item in report["businesses"] if item["tier"] != "UNKNOWN"}
    if not current:
        return []
    rows = db.execute(text("""
        SELECT a.id, item ->> 'business_id' AS business_id,
               array_agg(DISTINCT item ->> 'tier') AS tiers
        FROM argos_fleet_audits a JOIN argos_fleet_profiles p ON p.audit_id = a.id
        CROSS JOIN LATERAL jsonb_array_elements(p.observation -> 'businesses') AS b(item)
        WHERE a.started_at < :started_at AND a.completed_at IS NOT NULL
          AND item ->> 'tier' <> 'UNKNOWN' AND item ->> 'business_id' = ANY(:ids)
        GROUP BY a.id, a.started_at, item ->> 'business_id'
        ORDER BY a.started_at DESC
    """), {"started_at": audit["started_at"], "ids": list(current)}).mappings()
    changes, seen = [], set()
    for row in rows:
        business_id = row["business_id"]
        if business_id in seen or len(row["tiers"]) != 1:
            continue
        seen.add(business_id)
        old = row["tiers"][0]
        if old != current[business_id]["tier"]:
            changes.append({"business_id": business_id, "previous": old, "current": current[business_id]["tier"],
                            "consulted_at": current[business_id]["consulted_at"]})
    return changes


@worker_router.post("/heartbeat")
def heartbeat(db: Session = Depends(get_db)):
    db.execute(text("""
        INSERT INTO argos_fleet_worker_heartbeat VALUES (true, now())
        ON CONFLICT (singleton) DO UPDATE SET seen_at = excluded.seen_at
    """))
    db.commit()
    return {"online": True}


@admin_router.post("/evidence", status_code=201)
def record_verified_evidence(
    payload: VerifiedEvidence, db: Session = Depends(get_db), admin: User = Depends(get_current_admin),
):
    ref = registered_profile_ref(db, payload.profile_id)
    if payload.business_id not in business_targets(db, ref):
        raise HTTPException(409, "A BM precisa de vínculo exato e autorização vigente no Argos.")
    evidence_id = uuid4()
    db.execute(text("""
        INSERT INTO argos_fleet_meta_evidence (id, profile_id, business_id, observed_at, reviewed_by, payload)
        VALUES (:id, :profile, :business, :observed, :reviewer, CAST(:payload AS jsonb))
    """), {"id": evidence_id, "profile": payload.profile_id, "business": payload.business_id,
          "observed": payload.observed_at, "reviewer": admin.id,
          "payload": json.dumps(payload.model_dump(mode="json", exclude={"profile_id", "business_id", "observed_at"}))})
    db.commit()
    return {"id": evidence_id, "origin": "META_VERIFIED_EVIDENCE"}


@admin_router.get("/worker")
def worker_status(db: Session = Depends(get_db)):
    row = db.execute(text("""
        SELECT seen_at, seen_at > now() - interval '90 seconds' AS online FROM argos_fleet_worker_heartbeat
    """)).mappings().one_or_none()
    return dict(row) if row else {"online": False, "seen_at": None}


@worker_router.get("/audits")
def worker_audits(db: Session = Depends(get_db)):
    return [dict(row) for row in db.execute(text("""
        SELECT id, inventory_at FROM argos_fleet_audits a
        WHERE inventory_at IS NULL OR EXISTS (
            SELECT 1 FROM argos_fleet_profiles p WHERE p.audit_id = a.id AND observation IS NULL
        )
        ORDER BY started_at, id LIMIT 25
    """)).mappings()]


@worker_router.put("/audits/{audit_id}/inventory")
def submit_inventory(audit_id: UUID, payload: Inventory, db: Session = Depends(get_db)):
    audit = audit_row(db, audit_id, lock=True)
    ids = sorted(set(payload.profile_ids))
    metadata = {profile.profile_id: profile.model_dump() for profile in payload.profiles}
    if audit["inventory_at"] is not None:
        previous = audit_profiles(db, audit_id)
        if ids != [row["profile_id"] for row in previous] or (
            metadata and any(row["profile_metadata"] != metadata[row["profile_id"]] for row in previous)
        ):
            raise HTTPException(409, "O inventário desta auditoria já foi registrado.")
        return {"total_profiles": len(ids)}
    observed_at = datetime.now(timezone.utc)
    if ids:
        db.execute(text("""
            INSERT INTO argos_fleet_profiles (audit_id, profile_id, profile_metadata, registry_snapshot)
            VALUES (:audit_id, :profile_id, CAST(:metadata AS jsonb), CAST(:registry AS jsonb))
        """), [{"audit_id": audit_id, "profile_id": profile_id,
                "metadata": json.dumps(metadata.get(profile_id, {})),
                "registry": json.dumps(snapshot_registry(db, profile_id, observed_at)) if payload.reconcile_registry else None}
               for profile_id in ids])
    db.execute(text("""
        UPDATE argos_fleet_audits SET inventory_at = :now,
            completed_at = CASE WHEN :empty THEN :now ELSE NULL END WHERE id = :audit_id
    """), {"now": observed_at, "audit_id": audit_id, "empty": not ids})
    db.commit()
    return {"total_profiles": len(ids)}


@worker_router.get("/audits/{audit_id}/pending")
def pending_profiles(
    audit_id: UUID, db: Session = Depends(get_db), after: ProfileID | Literal[""] = "",
):
    audit_row(db, audit_id)
    return list(db.execute(text("""
        SELECT profile_id FROM argos_fleet_profiles
        WHERE audit_id = :audit_id AND observation IS NULL AND profile_id > :after
        ORDER BY profile_id LIMIT 100
    """), {"audit_id": audit_id, "after": after}).scalars())


@worker_router.get("/audits/{audit_id}/profiles/{profile_id}/targets")
def profile_targets(audit_id: UUID, profile_id: ProfileID, db: Session = Depends(get_db)):
    exists = db.execute(text("""
        SELECT 1 FROM argos_fleet_profiles WHERE audit_id = :audit_id AND profile_id = :profile_id
    """), {"audit_id": audit_id, "profile_id": profile_id}).scalar_one_or_none()
    if exists is None:
        raise HTTPException(404, "Perfil fora do inventário desta auditoria.")
    ref = registered_profile_ref(db, profile_id)
    return {"mapped": ref is not None, "business_ids": business_targets(db, ref)}


@worker_router.put("/audits/{audit_id}/profiles/{profile_id}")
def submit_observation(
    audit_id: UUID, profile_id: ProfileID, payload: Observation, db: Session = Depends(get_db),
):
    audit_row(db, audit_id, lock=True)
    params = {"audit_id": audit_id, "profile_id": profile_id}
    current = db.execute(text("""
        SELECT observation FROM argos_fleet_profiles
        WHERE audit_id = :audit_id AND profile_id = :profile_id
    """), params).one_or_none()
    if current is None:
        raise HTTPException(404, "Perfil fora do inventário desta auditoria.")
    observation = payload.model_dump(mode="json")
    observation["consulted_at"] = payload.consulted_at.astimezone(timezone.utc).isoformat()
    observation["businesses"].sort(key=lambda business: business["business_id"])
    if current.observation is not None:
        stored = Observation.model_validate(current.observation)
        previous = stored.model_dump(mode="json")
        previous["consulted_at"] = stored.consulted_at.astimezone(timezone.utc).isoformat()
        if previous != observation:
            raise HTTPException(409, "Este perfil já tem um resultado nesta auditoria.")
        return {"recorded": True}
    db.execute(text("""
        UPDATE argos_fleet_profiles SET observation = CAST(:observation AS jsonb)
        WHERE audit_id = :audit_id AND profile_id = :profile_id
    """), {**params, "observation": json.dumps(observation)})
    if payload.source == "meta_official":
        db.execute(text("""
            UPDATE argos_fleet_audits SET last_consulted_at = greatest(last_consulted_at, :consulted_at)
            WHERE id = :audit_id
        """), {"consulted_at": payload.consulted_at, "audit_id": audit_id})
    db.execute(text("""
        UPDATE argos_fleet_audits SET completed_at = now() WHERE id = :audit_id
          AND NOT EXISTS (SELECT 1 FROM argos_fleet_profiles p
                          WHERE p.audit_id = :audit_id AND p.observation IS NULL)
    """), {"audit_id": audit_id})
    db.commit()
    return {"recorded": True}
