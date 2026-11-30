import hashlib
import hmac
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.central_bms import argos_integration, providers, queue, routes, share_with_hardt, webhooks
from app.central_bms.store import contacts, rows, set_config, tier_limit
from app.core.database import get_db
from app.core.security import create_access_token

DB_URL = os.getenv("ARGOS_TEST_DATABASE_URL")
BASE = "/admin/central-bms"


class HelpersTest(TestCase):
    def test_csv_consent_validation_dedup_and_tier_formats(self):
        data, skipped = contacts("telefone;consentimento;nome\n5511999999999;sim;A\n+55 (11) 99999-9999;sim;B\n"
                                 "5511888888888;não;C\ninválido;sim;D")
        self.assertEqual(list(data), ["5511999999999"])
        self.assertEqual(skipped, 3)
        self.assertEqual(tier_limit("TIER_2K"), 2000)
        self.assertEqual(tier_limit("LIMIT_2K"), 2000)
        self.assertIsNone(tier_limit("LIMIT_NA"))

    def test_approved_infobip_origin_and_graph_cursor(self):
        self.assertEqual(providers.infobip_origin("https://site.api.infobip.com/"), "https://site.api.infobip.com")
        for url in ("http://site.api.infobip.com", "https://site.api.infobip.com@elsewhere.test",
                    "https://site.api.infobip.com/redirect"):
            with self.assertRaises(ValueError):
                providers.infobip_origin(url)
        with patch.object(providers, "request", side_effect=[
            {"data": [{"id": "12345"}], "paging": {"next": "ignored", "cursors": {"after": "opaque"}}},
            {"data": [{"id": "23456"}]},
        ]) as provider:
            self.assertEqual(len(providers.pages({}, "/me/assigned_whatsapp_business_accounts", "id")), 2)
            self.assertEqual(provider.call_args.args[4]["after"], "opaque")


@skipUnless(DB_URL, "Instância PostgreSQL descartável não configurada")
class ContractsTest(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine(DB_URL)
        cls.admin, cls.operator, cls.client_user = uuid4(), uuid4(), uuid4()
        migration = Path(__file__).resolve().parents[1] / "db/migrations/20261130_central_bms.sql"
        with cls.engine.connect() as conn:
            conn.execute(text("CREATE TABLE IF NOT EXISTS public.users (id uuid PRIMARY KEY)"))
            conn.execute(text("INSERT INTO public.users VALUES (:id)"), {"id": cls.admin})
            conn.commit()
            conn.exec_driver_sql(migration.read_text())
            conn.exec_driver_sql(migration.with_name("20261130_central_argos_share_checkpoint.sql").read_text())
            conn.commit()

    @classmethod
    def tearDownClass(cls):
        with cls.engine.begin() as conn:
            conn.exec_driver_sql("DROP SCHEMA central_bms CASCADE")
        cls.engine.dispose()

    def setUp(self):
        with Session(self.engine) as db:
            db.execute(text("""
                TRUNCATE central_bms.accounts,central_bms.templates,central_bms.config,
                         central_bms.opt_out,central_bms.events,central_bms.argos_share_checkpoints CASCADE
            """))
            for name, value in (("meta_token", "test-only-token"), ("infobip_key", "test-only-key"),
                                ("meta_app_secret", "app-fixture"), ("meta_verify_token", "verify-fixture"),
                                ("infobip_webhook_secret", "infobip-fixture"), ("worker_enabled", "true"),
                                ("sending_enabled", "true")):
                set_config(db, name, value)
            db.commit()
        app = FastAPI()
        app.include_router(routes.router)
        app.include_router(webhooks.router)

        def db_session():
            with Session(self.engine) as db:
                yield db

        app.dependency_overrides[get_db] = db_session
        def identity(db, uid):
            return SimpleNamespace(id=uid, is_active=True, is_admin=uid == self.admin,
                                   can_operate_argos_domains=uid == self.operator)
        patched = patch("app.auth.dependencies.get_user_by_id", side_effect=identity)
        patched.start()
        self.addCleanup(patched.stop)
        self.http = TestClient(app)
        self.headers = self.auth(self.admin)

    def auth(self, uid):
        return {"Authorization": "Bearer " + create_access_token(str(uid))}

    def test_access_and_signed_optout(self):
        for role in [self.operator, self.client_user]:
            for path in ["/accounts", "/templates", "/campaigns", "/config", "/argos", "/opt-out"]:
                self.assertEqual(self.http.get(BASE + path, headers=self.auth(role)).status_code, 403)
        self.assertEqual(self.http.get(BASE + "/config").status_code, 401)
        self.assertNotIn("test-only", self.http.get(BASE + "/config", headers=self.headers).text)
        url = "/webhooks/whatsapp/meta"
        self.assertEqual(self.http.get(url, params={"hub.mode": "subscribe", "hub.challenge": "7",
                                                    "hub.verify_token": "verify-fixture"}).text, "7")
        self.assertEqual(self.http.post(url, json={}).status_code, 403)
        raw = json.dumps({"entry":[{"changes":[{"field":"messages","value":{"messages":[
            {"from":"5511999999999","text":{"body":"SAIR!"}},
        ]}}]}]}).encode()
        signed = "sha256=" + hmac.new(b"app-fixture",raw,hashlib.sha256).hexdigest()
        self.assertEqual(self.http.post(url, content=raw, headers={"X-Hub-Signature-256": signed}).status_code, 200)
        self.assertEqual(self.http.post("/webhooks/whatsapp/infobip", headers={"X-Central-Webhook-Secret":"wrong"}, json={}).status_code, 403)
        self.assertEqual(self.http.post("/webhooks/whatsapp/infobip", auth=("central-bms", "infobip-fixture"), json={
            "results":[{"from":"5511888888888","message":{"text":"STOP"}}],
        }).status_code, 200)
        self.assertEqual(len(self.http.get(BASE + "/opt-out", headers=self.headers).json()), 2)

    def test_argos_import_requires_share_assignment_and_connected_real_number(self):
        def candidate(waba, conflict=False):
            return {"waba_id": waba, "business_id": "98989", "name": "Fixture",
                    "identity_conflict": conflict, "sources": ["ARGOS_WABA_JOB"]}
        source = {w: candidate(w, w == "30003") for w in ("30001", "30002", "30003", "30004")}
        assigned = {"30004"}

        def graph(provider, cfg, method, path, params):
            self.assertEqual(provider, "meta")
            if path == "/me":
                self.assertEqual(method, "GET")
                return {"id": argos_integration.SYSTEM_USER_ID}
            self.assertEqual((method, path), ("POST", "/30001/assigned_users"))
            self.assertEqual(json.loads(params["tasks"]), ["MANAGE"])
            self.assertEqual(params["user"], argos_integration.SYSTEM_USER_ID)
            assigned.add("30001")
            return {"success": True}

        def numbers(provider, cfg, waba):
            phone = "15551234567" if waba == "30004" else "5511999999999"
            return [{"id":waba+"0","phone":phone,"status":"CONNECTED"}]

        with (
            patch.object(argos_integration,"candidates",return_value=source),
            patch.object(argos_integration,"shared_ids",return_value={"30001","30003","30004"}),
            patch.object(argos_integration,"is_assigned",side_effect=lambda cfg,waba:waba in assigned),
            patch.object(providers,"request",side_effect=graph) as requests,
            patch.object(providers,"senders",side_effect=numbers),
        ):
            readonly = self.http.get(BASE + "/argos",headers=self.headers).json()
            self.assertFalse(readonly[0]["assigned"])
            requests.assert_not_called()
            result = self.http.post(BASE + "/argos/reconcile",headers=self.headers).json()
            self.assertTrue(result[0]["ready"] and result[0]["imported"])
            self.assertFalse(result[1]["shared"])
            self.assertTrue(result[2]["identity_conflict"])
            self.assertFalse(result[3]["connected"])
            self.assertEqual(requests.call_count,2)
            again = self.http.post(BASE + "/argos/reconcile",headers=self.headers).json()
            self.assertFalse(again[0]["imported"])
            self.assertEqual(again[0]["account_id"],result[0]["account_id"])
            self.assertEqual(requests.call_count,2)
        self.assertEqual(self.http.post(BASE + "/argos/reconcile",headers=self.auth(self.operator)).status_code,403)

    def test_share_stage_default_disabled_and_blocked_checkpoint_is_idempotent(self):
        with Session(self.engine) as db, patch.object(share_with_hardt,"candidates") as discover:
            self.assertEqual(share_with_hardt.prepare(db,self.admin,"30001","reference-proof")["state"],"DISABLED")
            discover.assert_not_called()
        with Session(self.engine) as db:
            set_config(db,"argos_share_with_hardt_enabled","true")
            db.commit()
            with (
                patch.object(share_with_hardt,"candidates",return_value={
                    "30001":{"business_id":"12345","identity_conflict":False},
                }),
                patch.object(share_with_hardt,"shared_ids",side_effect=providers.ProviderError(403,200)),
            ):
                for _ in range(2):
                    self.assertTrue(share_with_hardt.prepare(db,self.admin,"30001","reference-proof")["pause"])
                    db.commit()
            self.assertEqual(db.scalar(text("SELECT count(*) FROM central_bms.argos_share_checkpoints")),1)
            self.assertEqual(db.scalar(text("SELECT count(*) FROM central_bms.events WHERE action='SHARE_WITH_HARDT_BLOCKED'")),1)

    def account_template(self):
        with patch.object(providers, "request", return_value={"id":"12345","name":"Meta BM"}), patch.object(
            providers, "senders", side_effect=lambda provider,*args: [
                {"id": "55555" if provider == "meta" else "5511777777777",
                 "phone":"5511777777777" if provider == "infobip" else "5511666666666",
                 "tier":"LIMIT_2K" if provider=="infobip" else "TIER_2K","status":"CONNECTED"},
            ]
        ):
            meta = self.http.post(BASE + "/accounts", headers=self.headers, json={"provider":"meta","external_id":"12345"})
            info = self.http.post(BASE + "/accounts", headers=self.headers, json={"provider":"infobip","name":"IB",
                                                                               "phones":["5511777777777"]})
            with patch.object(providers, "meta_accounts", return_value=([{"id":"12345","name":"Meta BM"}], [])):
                repeated = self.http.post(BASE + "/accounts/import-meta", headers=self.headers, json={})
            self.assertEqual([meta.status_code, info.status_code, repeated.status_code], [201, 201, 200])
            self.assertEqual(repeated.json()["ids"], [meta.json()["id"]])
        template = self.http.post(BASE + "/templates", headers=self.headers, json={
            "name":"fixture","language":"pt_BR","category":"UTILITY","body":"Olá {{1}}","examples":["Pessoa"],
        })
        self.assertEqual(template.status_code, 201, template.text)
        self.assertEqual(template.json()["queued"], 2)
        with Session(self.engine) as db, patch.object(providers, "lookup_template", return_value=None), patch.object(
            providers, "create_template", side_effect=lambda provider,*args: {"id":provider,"status":"APPROVED"},
        ) as submit:
            queue.maintain_templates(db,{})
        self.assertEqual(submit.call_count, 2)
        return template.json()["id"], [meta.json()["id"],info.json()["id"]]

    def test_multi_provider_queue_pacing_quota_restriction_and_restart(self):
        template, accounts = self.account_template()
        self.http.patch(BASE + "/accounts/" + accounts[1], headers=self.headers, json={"daily_limit":1})
        campaign = self.http.post(BASE + "/campaigns", headers=self.headers, json={
            "name":"Fixture","template_id":template,"accounts":accounts,"pacing":20,"variables":["{nome}"],
            "csv":"telefone,consentimento,nome\n5511999999999,sim,A\n5511888888888,sim,B\n5511555555555,sim,C",
        })
        self.assertEqual(campaign.status_code, 201, campaign.text)
        with patch.object(queue, "engine", self.engine), patch.object(
            providers, "send_message", return_value="already-accepted",
        ) as send:
            queue.tick()
            queue.tick()
            self.assertEqual(send.call_count, 2)
            self.assertNotEqual(send.call_args_list[0].args[0]["sender_id"], send.call_args_list[1].args[0]["sender_id"])
            queue.tick()
            self.assertEqual(send.call_count, 2)
        with Session(self.engine) as db:
            db.execute(text("UPDATE central_bms.senders SET last_attempt_at=now()-interval '1 minute'"))
            db.commit()
        with patch.object(queue, "engine", self.engine), patch.object(
            providers, "send_message", side_effect=providers.ProviderError(400,131048),
        ) as send:
            queue.tick()
            self.assertEqual(send.call_count, 1)
        campaign_id = campaign.json()["id"]
        denied = self.http.post(f"{BASE}/campaigns/{campaign_id}/redistribute", headers=self.headers)
        self.assertEqual(denied.status_code, 409)
        self.assertIn("Telefone", self.http.get(f"{BASE}/campaigns/{campaign_id}/report.csv",headers=self.headers).text)
        with Session(self.engine) as db:
            db.execute(text("""
                UPDATE central_bms.messages SET status='dispatching',attempted_at=now()-interval '3 minutes'
                WHERE status='failed'
            """))
            db.commit()
        with patch.object(queue, "engine", self.engine), patch.object(providers,"send_message") as send:
            queue.tick()
            send.assert_not_called()
        with Session(self.engine) as db:
            state = rows(db, "SELECT status FROM central_bms.messages WHERE status='uncertain'")
            self.assertEqual(state, [{"status":"uncertain"}])
