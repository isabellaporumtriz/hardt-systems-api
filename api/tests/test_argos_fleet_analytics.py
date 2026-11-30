from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import os
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.argos import fleet_analytics as fleet
from app.argos.worker_routes import settings
from app.argos.fleet_registry import business_targets, registered_profile_ref
from app.auth.dependencies import get_current_user
from app.core.database import get_db
from ops import argos_fleet_worker as worker
from ops.argos_fleet_worker import ServiceHTTPError, adspower_inventory, collect_registered_meta, meta_observation

DB_URL = os.getenv("ARGOS_TEST_DATABASE_URL")
ADMIN = "/admin/argos/fleet/audits"
WORKER = "/argos-fleet-worker/audits"
HEADERS = {"X-Argos-Worker-Token": "test-worker-token"}
MIGRATION = Path(__file__).resolve().parents[1] / "db/migrations/20261128_argos_fleet_analytics.sql"


def observation(access="accessible", **fields):
    return {
        "source": "meta_official",
        "consulted_at": datetime.now(timezone.utc).isoformat(),
        "access": access,
        **fields,
    }


def test_app():
    app = FastAPI()
    app.include_router(fleet.admin_router)
    app.include_router(fleet.worker_router)
    return app


class FleetAnalyticsTest(TestCase):
    def test_summary_deduplicates_and_preserves_unknown_and_conflicting_values(self):
        entries = [
            observation(businesses_complete=True, confirmed_bm_capacity=0, businesses=[
                {"business_id": "123", "verification": "verified", "messaging_limit": 1000},
                {"business_id": "456", "waba_status": "restricted"},
            ]),
            observation(businesses=[
                {"business_id": "123", "verification": "pending", "messaging_limit": 2000},
            ]),
            observation("restricted"),
            None,
        ]
        report = fleet.summarize([
            {"profile_id": str(index), "observation": fleet.Observation.model_validate(raw).model_dump() if raw else None}
            for index, raw in enumerate(entries)
        ])
        self.assertEqual(report["total_profiles"], 4)
        self.assertEqual(report["analyzed_profiles"], 3)
        self.assertEqual(report["theoretical_capacity"], 8)
        self.assertEqual(report["distinct_businesses"], 2)
        self.assertEqual(report["profile_coverage"][1]["confirmed_businesses"], 1)
        self.assertFalse(report["profile_coverage"][1]["complete"])
        self.assertIsNone(report["profile_coverage"][2]["confirmed_businesses"])
        self.assertEqual(report["businesses_per_profile"], {"2": 1, "unknown": 2})
        self.assertEqual(report["messaging_limits"], {"unknown": 2})
        self.assertEqual(report["verification"], {"unknown": 2})
        self.assertEqual(report["waba_status"], {"unknown": 1, "restricted": 1})
        self.assertEqual(report["access"], {"accessible": 2, "restricted": 1})
        self.assertEqual(report["confirmed_capacity"], 0)
        self.assertEqual(report["confirmed_capacity_profiles"], 1)
        self.assertIsNone(fleet.summarize([])["confirmed_capacity"])

    def test_evidence_cannot_claim_data_for_unavailable_profile_or_accept_secrets(self):
        for raw in (
            observation("unavailable", confirmed_bm_capacity=2),
            observation("unavailable", businesses_complete=True),
            observation(businesses=[{"business_id": "invalid"}]),
            observation(businesses=[{"business_id": "123"}, {"business_id": "123"}]),
            observation(token="must-never-be-accepted"),
        ):
            with self.assertRaises(ValidationError):
                fleet.Observation.model_validate(raw)

    def test_ads_power_inventory_is_paginated_and_only_serializes_ids(self):
        seen = []

        def fetch(params):
            seen.append(params)
            profiles = range(100) if params["page"] == 1 else range(100, 101)
            return {"code": 0, "data": {"page": params["page"], "list": [
                {"group_id": "authorized", "user_id": f"profile-{index}", "password": "ignored"}
                for index in profiles
            ]}}

        inventory = adspower_inventory(fetch, ["authorized"], pause=lambda _: None)
        self.assertEqual([params["page"] for params in seen], [1, 2])
        self.assertEqual(len(inventory.profile_ids), 101)
        self.assertNotIn("ignored", inventory.model_dump_json())
        with self.assertRaisesRegex(RuntimeError, "fora do grupo"):
            adspower_inventory(fetch, ["unauthorized"], pause=lambda _: None)

    def test_pilot_works_without_backend_or_writes(self):
        with (
            patch.dict(os.environ, {"ARGOS_FLEET_ADSPOWER_GROUPS": "approved"}, clear=True),
            patch("sys.argv", ["worker", "pilot", "--prompt-adspower-key"]),
            patch.object(worker, "adspower_connection", return_value=("http://127.0.0.1:50325", {})) as connection,
            patch.object(worker, "request_json", return_value={
                "code": 0, "data": {"page": 1, "list": [{"user_id": "p1", "group_id": "approved"}]},
            }) as request,
            patch.object(worker.time, "sleep"),
            patch("builtins.print") as output,
        ):
            worker.main()
        connection.assert_called_once_with(prompt=True)
        self.assertEqual(request.call_count, 1)
        self.assertTrue(request.call_args.args[2].startswith("/api/v1/user/list?"))
        self.assertEqual(len(request.call_args.args), 4)
        output.assert_called_once_with('{"total_authorized_profiles": 1}')

    def test_meta_collection_queries_authorized_ids_and_maps_only_documented_fields(self):
        seen = []

        def fetch(business_id):
            seen.append(business_id)
            if business_id == "345":
                raise ServiceHTTPError(400, 200)
            return {
                "id": business_id, "verification_status": "pending_need_more_info",
                "whatsapp_business_manager_messaging_limit": "TIER_UNLIMITED",
            }

        result = meta_observation(fetch, ["345", "123", "123"])
        self.assertEqual(seen, ["123", "345"])
        self.assertFalse(result.businesses_complete)
        self.assertIsNone(result.confirmed_bm_capacity)
        self.assertEqual(result.businesses[0].verification, "pending")
        self.assertEqual(result.businesses[0].messaging_limit, "unlimited")
        self.assertEqual(result.businesses[0].waba_status, "unknown")
        self.assertEqual(meta_observation(fetch, ["345"]).access, "unavailable")

        def throttled(_):
            raise ServiceHTTPError(429)

        limited = meta_observation(throttled, ["123", "345"])
        self.assertEqual(limited.queries_unavailable, 2)
        self.assertEqual(limited.access, "unavailable")
        with self.assertRaisesRegex(RuntimeError, "Business ID diferente"):
            meta_observation(lambda _: {"id": "999"}, ["123"])

    def test_tier_values_and_complete_capacity_use_independent_evidence(self):
        def profile(profile_id, complete, tiers):
            value = observation(businesses_complete=complete, businesses=[
                {"business_id": str(100 + index), "tier": tier}
                for index, tier in enumerate(tiers)
            ])
            return {"profile_id": profile_id, "observation": fleet.Observation.model_validate(value).model_dump()}

        report = fleet.summarize([
            profile("p1", True, []), profile("p2", True, ["TIER_50"]),
            profile("p3", False, ["TIER_50", "UNTIERED"]), profile("p4", True, ["TIER_50", "UNTIERED", "UNKNOWN"]),
        ])
        self.assertEqual(report["tiers"], {"TIER_50": 1, "UNTIERED": 1, "UNKNOWN": 1})
        self.assertEqual(report["theoretical_slots"], 3)
        self.assertEqual(report["above_planning_capacity"], 1)
        self.assertEqual(report["complete_profiles"], 3)
        self.assertEqual(report["incomplete_profiles"], 1)
        self.assertEqual(report["businesses_per_profile"]["0"], 1)

    def test_ads_group_label_uses_official_response_and_not_tier(self):
        groups = worker.ads_group_names(lambda params: {"code": 0, "data": {
            "page": params["page"], "list": [{"group_id": "42", "group_name": "2K"}],
        }})
        inventory = adspower_inventory(lambda params: {"code": 0, "data": {
            "page": params["page"], "list": [{"user_id": "p1", "group_id": "42", "name": "Perfil"}],
        }}, [None], pause=lambda _: None, group_names=groups)
        self.assertEqual(inventory.profiles[0].group_name, "2K")
        self.assertEqual(inventory.profiles[0].name, "Perfil")

    def test_official_graph_collects_owned_wabas_and_keeps_status_separate(self):
        answers = [
            {"id": "123", "name": "Empresa", "verification_status": "verified",
             "whatsapp_business_manager_messaging_limit": "TIER_50"},
            {"data": [{"id": "555", "health_status": {"entities": [
                {"entity_type": "WABA", "can_send_message": "BLOCKED"},
            ]}}], "paging": {"next": "unused", "cursors": {"after": "safe-cursor"}}},
            {"data": [{"id": "555"}, {"id": "666"}]},
        ]
        with patch.object(worker, "request_json", side_effect=answers) as get:
            result = meta_observation(worker.graph_reader(None, "fixture", "v25.0"), ["123"])
        self.assertIn("after=safe-cursor", get.call_args.args[2])
        business = result.businesses[0]
        self.assertEqual(business.tier, "TIER_50")
        self.assertEqual(business.messaging_limit, 50)
        self.assertEqual(business.waba_ids, ["555", "666"])
        self.assertEqual(business.waba_status, "restricted")
        self.assertEqual(business.account_status, "unknown")

    def test_meta_token_is_scoped_to_the_exact_profile(self):
        with patch.dict(os.environ, {
            "ARGOS_FLEET_META_PROFILE_ID": "p1", "ARGOS_FLEET_META_ACCESS_TOKEN": "profile-one",
        }, clear=True), patch.object(worker, "keychain_secret", return_value=None) as keychain:
            self.assertEqual(worker.profile_meta_token("p1"), "profile-one")
            self.assertIsNone(worker.profile_meta_token("p2"))
        keychain.assert_called_once_with("ARGOS_FLEET_META_GRAPH_TOKEN.p2")

    def test_registry_targets_require_matching_ids_and_existing_authorization(self):
        accepted = SimpleNamespace(business_id="123")
        revoked = SimpleNamespace(business_id="456")
        mismatched = SimpleNamespace(business_id="789")
        db = Mock()
        db.execute.side_effect = [
            [("123", accepted), (None, accepted), ("456", revoked), ("111", mismatched)],
            [("op-current", "123"), ("op-sold", "123")],
            [("123", accepted)],
            [("op-current", "123")],
        ]
        with (
            patch("app.argos.fleet_registry.verify_enterprise_authorization_v2",
                  side_effect=lambda _, operation: operation is accepted),
            patch("app.argos.fleet_registry.build_bm_state_map", return_value={
                "op-current": {"status": "READY"}, "op-sold": {"status": "SOLD"},
            }),
        ):
            self.assertEqual(business_targets(db, "meta-test"), [])
            self.assertEqual(business_targets(db, "meta-test"), ["123"])

    def test_missing_registry_binding_or_authorization_never_calls_meta(self):
        def forbidden(_):
            self.fail("Meta called without an authorized target")

        for mapped, issue in ((False, "unmapped_profile"), (True, "no_authorized_targets")):
            result = collect_registered_meta({"mapped": mapped, "business_ids": []}, forbidden)
            self.assertEqual(result.coverage_issue, issue)
            self.assertEqual(result.source, "argos_registry")
            self.assertFalse(result.businesses_complete)

    def test_admin_and_worker_authentication_are_separate(self):
        app = test_app()
        with TestClient(app) as client, patch.object(settings, "argos_worker_token", HEADERS["X-Argos-Worker-Token"]):
            self.assertEqual(client.get(ADMIN, headers=HEADERS).status_code, 401)
            self.assertEqual(client.get(WORKER, headers={"Authorization": "Bearer irrelevant"}).status_code, 401)
            app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
                is_admin=False, can_operate_argos_domains=False,
            )
            self.assertEqual(client.get(ADMIN).status_code, 403)
            self.assertEqual(client.post(ADMIN).status_code, 403)
            app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
                is_admin=False, can_operate_argos_domains=True,
            )
            self.assertEqual(client.post("/admin/argos/fleet/evidence", json={}).status_code, 403)



@skipUnless(DB_URL, "ARGOS_TEST_DATABASE_URL ausente (PostgreSQL descartável)")
class FleetPostgresTest(TestCase):
    def setUp(self):
        self.engine = create_engine(DB_URL)
        self.addCleanup(self.engine.dispose)
        self.schema = f"fleet_test_{uuid4().hex}"
        with self.engine.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {self.schema}")
        self.addCleanup(self.drop_schema)
        with self.engine.connect() as conn:
            conn.exec_driver_sql(f"SET search_path TO {self.schema}")
            conn.exec_driver_sql(f"CREATE TABLE {self.schema}.users (id uuid PRIMARY KEY)")
            self.reviewer = uuid4()
            conn.execute(fleet.text(f"INSERT INTO {self.schema}.users VALUES (:id)"), {"id": self.reviewer})
            conn.commit()
            conn.exec_driver_sql(MIGRATION.read_text())
            conn.exec_driver_sql(MIGRATION.with_name("20261130_argos_operator_access.sql").read_text())
            conn.commit()
        app = test_app()
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(is_admin=True, id=self.reviewer)
        app.dependency_overrides[get_db] = self.session
        self.client = TestClient(app)
        token = patch.object(settings, "argos_worker_token", HEADERS["X-Argos-Worker-Token"])
        token.start()
        self.addCleanup(token.stop)

    def drop_schema(self):
        with self.engine.begin() as conn:
            conn.exec_driver_sql(f"DROP SCHEMA {self.schema} CASCADE")

    def session(self):
        with Session(self.engine) as db:
            db.connection().exec_driver_sql(f"SET LOCAL search_path TO {self.schema}")
            yield db

    def test_registry_uses_successful_exact_bindings_and_rejects_ambiguity(self):
        with Session(self.engine) as db:
            db.connection().exec_driver_sql("""
                CREATE TEMP TABLE argos_control_jobs (action text, status text, profile_ref text, result jsonb);
                INSERT INTO argos_control_jobs VALUES
                  ('IMPORT_ADSPOWER_PROFILE','succeeded','m1','{"profile_ref":"m1","adspower_profile_id":"p1"}'),
                  ('IMPORT_ADSPOWER_PROFILE','succeeded','m1','{"profile_ref":"m1","adspower_profile_id":"p1"}'),
                  ('IMPORT_ADSPOWER_PROFILE','failed','m9','{"profile_ref":"m9","adspower_profile_id":"p1"}'),
                  ('IMPORT_ADSPOWER_PROFILE','succeeded','m2','{"profile_ref":"m2","adspower_profile_id":"p2"}'),
                  ('IMPORT_ADSPOWER_PROFILE','succeeded','m2','{"profile_ref":"m2","adspower_profile_id":"p3"}'),
                  ('IMPORT_ADSPOWER_PROFILE','succeeded','m3','{"profile_ref":"m3","adspower_profile_id":"p2"}'),
                  ('IMPORT_ADSPOWER_PROFILE','succeeded','m4','{"profile_ref":"other","adspower_profile_id":"p4"}');
            """)
            self.assertEqual(registered_profile_ref(db, "p1"), "m1")
            for key in ("p2", "p3", "p4", "missing"):
                self.assertIsNone(registered_profile_ref(db, key))

    def test_audit_history_comparison_tier_changes_and_worker_status(self):
        self.assertFalse(self.client.get("/admin/argos/fleet/worker").json()["online"])
        self.assertEqual(self.client.post("/argos-fleet-worker/heartbeat", headers=HEADERS).status_code, 200)
        self.assertTrue(self.client.get("/admin/argos/fleet/worker").json()["online"])

        def audit(profile, tier):
            audit_id = self.client.post(ADMIN).json()["id"]
            route = f"{WORKER}/{audit_id}"
            inventory = {"source": "adspower_local_api", "profile_ids": [profile], "profiles": [
                {"profile_id": profile, "name": "Teste", "group_id": "0"},
            ]}
            self.assertEqual(self.client.put(route + "/inventory", headers=HEADERS, json=inventory).status_code, 200)
            self.assertEqual(self.client.post(ADMIN).status_code, 409)
            result = observation(businesses=[{"business_id": "123", "tier": tier}])
            self.assertEqual(self.client.put(f"{route}/profiles/{profile}", headers=HEADERS, json=result).status_code, 200)
            return self.client.get(f"{ADMIN}/{audit_id}").json()

        first = audit("p1", "TIER_50")
        audit("p1", "UNKNOWN")
        last = audit("p2", "TIER_250")
        self.assertEqual(last["comparison"]["new_profiles"], ["p2"])
        self.assertEqual(last["comparison"]["not_visible_profiles"], ["p1"])
        self.assertEqual(last["tier_changes"][0]["previous"], "TIER_50")
        self.assertEqual(last["tier_changes"][0]["current"], "TIER_250")
        self.assertIsNotNone(first["completed_at"])
        self.assertEqual(last["profile_coverage"][0]["name"], "Teste")

    def test_verified_interface_evidence_remains_distinct_from_graph_and_group(self):
        rows = [
            {"business_id": "123", "name": "Ativa", "status": "REGISTERED", "source": "AR_GO_REGISTRY",
             "historical_message_capacity": 250},
            {"business_id": "789", "name": "Vendida", "status": "SOLD", "source": "AR_GO_REGISTRY",
             "historical_message_capacity": None},
        ]
        evidence = {"profile_id": "p1", "business_id": "123", "source": "meta_business_suite",
                    "reference": "evidence-001", "observed_at": datetime.now(timezone.utc).isoformat(),
                    "tier": "TIER_2K", "verification": "verified"}
        with (
            patch.object(fleet, "registered_profile_ref", return_value="mapped"),
            patch.object(fleet, "registry_businesses", return_value=rows),
            patch.object(fleet, "business_targets", return_value=["123"]),
        ):
            self.assertEqual(self.client.post("/admin/argos/fleet/evidence", json={
                **evidence, "business_id": "789",
            }).status_code, 409)
            result = self.client.post("/admin/argos/fleet/evidence", json=evidence)
            self.assertEqual(result.status_code, 201)
            self.assertEqual(result.json()["origin"], "META_VERIFIED_EVIDENCE")
            audit_id = self.client.post(ADMIN).json()["id"]
            result = self.client.put(f"{WORKER}/{audit_id}/inventory", headers=HEADERS, json={
                "source": "adspower_local_api", "profile_ids": ["p1"], "reconcile_registry": True,
                "profiles": [{"profile_id": "p1", "group_id": "1", "group_name": "1 BM 250"}],
            })
            self.assertEqual(result.status_code, 200)
        report = self.client.get(f"{ADMIN}/{audit_id}").json()
        self.assertEqual(report["registered_businesses"], 1)
        self.assertEqual(report["sold_businesses"], 1)
        self.assertEqual(report["tiers"], {})
        self.assertEqual(report["visual_tiers"], {"TIER_2K": 1})
        self.assertEqual(report["operational_declarations"], {"1 BM 250": 1})
        self.assertIsNone(report["theoretical_slots"])
        saved = report["profile_coverage"][0]["registry"]["businesses"][0]["evidence"]
        self.assertEqual(saved["reviewed_by"], str(self.reviewer))
        self.assertEqual(saved["reference"], "evidence-001")

    def test_end_to_end_inventory_observations_history_and_competing_workers(self):
        start = self.client.post(ADMIN)
        self.assertEqual(start.status_code, 201)
        self.assertEqual(self.client.post(ADMIN).status_code, 409)
        audit_id = start.json()["id"]
        endpoint = f"{WORKER}/{audit_id}"
        self.assertIsNone(self.client.get(f"{ADMIN}/{audit_id}").json()["total_profiles"])
        invalid = self.client.put(endpoint + "/profiles/p1", headers=HEADERS,
                                  json=observation(token="opaque-secret-sentinel"))
        self.assertEqual(invalid.status_code, 422)
        self.assertNotIn("opaque-secret-sentinel", invalid.text)
        self.assertEqual(self.client.get(WORKER, headers=HEADERS).json()[0]["id"], audit_id)
        inventory = {"source": "adspower_local_api", "profile_ids": ["p1", "p2", "p1"]}
        for _ in range(2):
            self.assertEqual(self.client.put(endpoint + "/inventory", headers=HEADERS, json=inventory).json(),
                             {"total_profiles": 2})
        self.assertEqual(self.client.get(endpoint + "/pending", headers=HEADERS).json(), ["p1", "p2"])
        self.assertEqual(self.client.get(endpoint + "/pending?after=p1", headers=HEADERS).json(), ["p2"])
        with patch.object(fleet, "registered_profile_ref", return_value="meta-1"), patch.object(
            fleet, "business_targets", return_value=["123"],
        ):
            route = endpoint + "/profiles/p1/targets"
            self.assertEqual(self.client.get(route).status_code, 401)
            self.assertEqual(self.client.get(route, headers=HEADERS).json(), {"mapped": True, "business_ids": ["123"]})
            self.assertEqual(self.client.get(endpoint + "/profiles/unlisted/targets", headers=HEADERS).status_code, 404)

        payloads = [observation(businesses_complete=True, businesses=[
            {"business_id": "123", "verification": "verified"},
        ]), observation("unavailable"), observation("restricted")]
        gate = Barrier(3)

        def submit(index):
            gate.wait(timeout=10)
            profile = "p1" if index < 2 else "p2"
            return self.client.put(f"{endpoint}/profiles/{profile}", headers=HEADERS, json=payloads[index]).status_code

        with ThreadPoolExecutor(max_workers=3) as executor:
            result = list(executor.map(submit, range(3)))
        self.assertEqual(sorted(result), [200, 200, 409])
        winner = result[:2].index(200)
        self.assertEqual(self.client.put(endpoint + "/profiles/p1", headers=HEADERS, json=payloads[winner]).status_code, 200)
        self.assertEqual(self.client.put(endpoint + "/profiles/other", headers=HEADERS, json=payloads[0]).status_code, 404)
        self.assertEqual(self.client.get(WORKER, headers=HEADERS).json(), [])
        self.assertEqual(self.client.get(ADMIN).json()[0]["analyzed_profiles"], 2)
        report = self.client.get(f"{ADMIN}/{audit_id}").json()
        self.assertEqual(report["theoretical_capacity"], 4)
        self.assertEqual(report["distinct_businesses"], int(winner == 0))
        self.assertIsNotNone(report["last_consulted_at"])
