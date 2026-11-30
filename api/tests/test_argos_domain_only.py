"""Domain-only contracts against a disposable PostgreSQL database.

Set ARGOS_TEST_DATABASE_URL to enable the integration tests. All external
Cloudflare, R2 and public HTTPS traffic is mocked.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from email.message import Message
import os
import socket
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import MagicMock, patch
from uuid import uuid4

from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.argos import domain_binding, domain_only, domain_only_routes
from app.argos.domain_inventory_cloudflare_v2 import collect_publication_inventory, list_publication_zones
from app.core.database import get_db
from app.core.security import create_access_token, hash_password
from app.main import app

ROOT = "empresabra.com"
BASE = "/api/v1/admin/argos/domains"
DB_URL = os.getenv("ARGOS_TEST_DATABASE_URL")
MIGRATIONS = Path(__file__).resolve().parents[1] / "db/migrations"


class DomainHelpersTest(TestCase):
    def test_capacity_duplicate_and_technical_hosts(self):
        used = {f"empresa{i}.{ROOT}" for i in range(10)}
        self.assertFalse(domain_only.company_hostname(f"mail.{ROOT}", ROOT))
        self.assertFalse(domain_only.company_hostname(f"key._domainkey.{ROOT}", ROOT))
        self.assertTrue(domain_only.company_hostname(f"empresa.{ROOT}", ROOT))
        domain_only.check_capacity(f"nova.{ROOT}", set(list(used)[:9]), set())
        for occupied in (used, used | {f"extra.{ROOT}"}):
            with self.assertRaisesRegex(domain_only.DomainOnlyConflict, "capacidade"):
                domain_only.check_capacity(f"nova.{ROOT}", occupied, set())
        with self.assertRaisesRegex(domain_only.DomainOnlyConflict, "ocupado"):
            domain_only.check_capacity(f"nova.{ROOT}", set(), {f"nova.{ROOT}"})

    def test_inventory_combines_pages_and_dns_without_counting_technical(self):
        records = {
            "/zones": [{"name": ROOT, "status": "active", "id": "zone", "account": {"id": "account"}}],
            "/zones/zone/dns_records": [
                {"name": f"empresa.{ROOT}", "type": "A"},
                {"name": f"mail.{ROOT}", "type": "A"},
                {"name": f"exclusivo.{ROOT}", "type": "TXT"},
                {"name": f"key._domainkey.{ROOT}", "type": "TXT"},
            ],
            "/accounts/account/pages/projects": [{"name": "project"}],
            "/accounts/account/pages/projects/project/domains": [{"name": f"pages.{ROOT}"}],
        }
        with patch("app.argos.domain_inventory_cloudflare_v2._token", return_value="mock"), patch(
            "app.argos.domain_inventory_cloudflare_v2._get",
            side_effect=lambda token, route, params: {"result": records[route]},
        ):
            used, collisions = collect_publication_inventory(ROOT, {ROOT}, domain_only.company_hostname)
        self.assertEqual(used, {f"empresa.{ROOT}", f"pages.{ROOT}"})
        self.assertIn(f"exclusivo.{ROOT}", collisions)

    def test_management_lists_all_cloudflare_pages(self):
        with patch("app.argos.domain_inventory_cloudflare_v2._token", return_value="mock"), patch(
            "app.argos.domain_inventory_cloudflare_v2._get",
            side_effect=[
                {"result": [{"name": ROOT}], "result_info": {"page": 1, "total_pages": 2, "total_count": 2}},
                {"result": [{"name": "nucleodepaginasbr.com"}], "result_info": {"page": 2, "total_pages": 2, "total_count": 2}},
            ],
        ) as request:
            self.assertEqual([zone["name"] for zone in list_publication_zones()], [ROOT, "nucleodepaginasbr.com"])
            self.assertEqual(request.call_args.args[2], {"per_page": 50, "page": 2})

    def test_conditional_upload_preserves_existing_page_and_retries_same_object(self):
        row = {"id": uuid4(), "hostname": f"nova.{ROOT}", "html": "<html></html>"}
        client = MagicMock()
        domain_only.upload_once(client, "pages", row)
        sent = client.put_object.call_args.kwargs
        self.assertEqual(sent["IfNoneMatch"], "*")
        client.put_object.side_effect = ClientError({"ResponseMetadata": {"HTTPStatusCode": 412}}, "PutObject")
        client.head_object.return_value = {"Metadata": {}}
        with self.assertRaises(domain_only.DomainOnlyConflict):
            domain_only.upload_once(client, "pages", row)
        client.head_object.return_value = {"Metadata": sent["Metadata"]}
        domain_only.upload_once(client, "pages", row)

    def test_public_https_falls_back_to_public_dns_and_preserves_tls_hostname(self):
        hostname = f"nova.{ROOT}"
        connection = domain_only.PublicHTTPSConnection(hostname, timeout=5)
        connection._context = MagicMock()
        with patch.object(socket, "getaddrinfo", side_effect=socket.gaierror(8, "DNS local")), patch.object(
            domain_only, "_public_dns_addresses", return_value=["104.21.11.16", "172.67.147.141"],
        ) as resolve, patch.object(socket, "create_connection") as connect:
            raw = MagicMock()
            connect.side_effect = [TimeoutError(), raw]
            connection.connect()
            resolve.assert_called_once_with(hostname)
            self.assertEqual(connect.call_args.args, (("172.67.147.141", 443), 5))
            connection._context.wrap_socket.assert_called_once_with(
                raw.__enter__.return_value.dup.return_value, server_hostname=hostname,
            )

    def test_public_https_rejects_nonpublic_dns_addresses(self):
        connection = domain_only.PublicHTTPSConnection(f"nova.{ROOT}", timeout=5)
        with patch.object(socket, "getaddrinfo", return_value=[]), patch.object(
            domain_only, "_public_dns_addresses", return_value=["127.0.0.1"],
        ), patch.object(socket, "create_connection") as connect:
            with self.assertRaises(domain_only.PublicDNSUnavailable):
                connection.connect()
            connect.assert_not_called()

    def test_only_cloudflare_analytics_insertion_is_ignored(self):
        expected = b"<html><body><p>Empresa conferida</p></body></html>"
        beacon = (
            b'<script type="module" src="https://static.cloudflareinsights.com/beacon.min.js/v123abc" '
            b'integrity="sha512-' + b"A" * 86 + b"==\" data-cf-beacon='{}' "
            b'crossorigin="anonymous"></script>\n'
        )
        public = expected.replace(b"</body>", beacon + b"</body>")
        self.assertTrue(domain_only._matches_stored_html(public, expected))
        for changed in (
            public.replace(b"Empresa conferida", b"Empresa alterada"),
            public.replace(b"static.cloudflareinsights.com", b"example.com"),
            public.replace(b'crossorigin="anonymous"', b'crossorigin="anonymous" onload="alert(1)"'),
            public.replace(beacon, beacon * 2),
        ):
            self.assertFalse(domain_only._matches_stored_html(changed, expected))

    def test_revalidation_requires_the_exact_meta_in_public_head(self):
        identifier = uuid4()
        company = {"razao_social": "<Empresa>", "cnpj": "11222333000181"}
        html, meta = domain_only.build_html(company, None, "abc123", identifier)
        self.assertIn("&lt;Empresa&gt;", html)
        row = {"id": identifier, "hostname": f"nova.{ROOT}", "root_domain": ROOT, "meta_content": meta, "html": html}
        headers = Message()
        headers["Content-Type"] = "text/html; charset=utf-8"
        with patch.object(domain_only, "PublicHTTPSConnection") as connection:
            response = connection.return_value.getresponse.return_value
            response.status = 200
            response.headers = headers
            response.read.return_value = html.encode()
            self.assertEqual(domain_only.probe_publication(row), ("verified", True))
            response.read.return_value = html.replace(
                '<meta name="facebook-domain-verification" content="abc123">', "<!-- abc123 -->"
            ).encode()
            self.assertEqual(domain_only.probe_publication(row), ("meta_mismatch", False))
            response.read.return_value = b"<html><head></head></html>"
            self.assertEqual(domain_only.probe_publication(row), ("content_mismatch", None))
            response.status = 302
            self.assertEqual(domain_only.probe_publication(row), ("http_error", None))


class AnonymousContractTest(TestCase):
    def test_all_domain_routes_and_bm_inventory_require_token(self):
        client = TestClient(app)
        new_id = uuid4()
        paths = [
            ("GET", "/inventory"), ("GET", "/companies"), ("GET", "/publications"),
            ("POST", "/cnpj/preview"), ("POST", "/publications"),
            ("POST", f"/publications/{new_id}/publish"),
            ("POST", f"/publications/{new_id}/revalidate"),
        ]
        for method, path in paths:
            with self.subTest(method=method, path=path):
                self.assertEqual(client.request(method, BASE + path).status_code, 401)
        self.assertEqual(client.get("/api/v1/admin/argos/bms").status_code, 401)
        self.assertEqual(client.get("/api/v1/admin/argos/bms", headers={"Authorization": "Bearer invalid"}).status_code, 401)


@skipUnless(DB_URL, "ARGOS_TEST_DATABASE_URL is unset (requires disposable PostgreSQL)")
class PublicationContractTest(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine(DB_URL)
        cls.schema = "argos_test_" + uuid4().hex
        with cls.engine.begin() as db:
            db.execute(text(f'CREATE SCHEMA "{cls.schema}"'))
            db.execute(text(f'SET LOCAL search_path TO "{cls.schema}"'))
            db.execute(text("""
                CREATE TABLE users (
                    id uuid PRIMARY KEY, created_at timestamptz DEFAULT now(), updated_at timestamptz DEFAULT now(),
                    name varchar, email varchar, password_hash varchar, is_admin boolean, is_active boolean,
                    asaas_customer_id varchar
                );
                CREATE TABLE argos_operations (
                    id uuid PRIMARY KEY, created_at timestamptz DEFAULT now(), updated_at timestamptz DEFAULT now(),
                    created_by_user_id uuid REFERENCES users(id), company_name varchar, client_slug varchar UNIQUE,
                    status varchar, current_step varchar, domain_candidates json, domain varchar, site_url varchar,
                    business_id varchar, last_message text, company_data json, company_data_confirmed_at timestamptz,
                    legacy_reconciliation_status varchar, legacy_source varchar, legacy_evidence json,
                    legacy_reconciled_at timestamptz
                );
                CREATE TABLE argos_domain_reservations_v2 (root_domain varchar, hostname varchar);
            """))
            for name in ("20261030_argos_v2_enterprise_authorizations.sql", "20261127_argos_domain_only.sql", "20261127_argos_domain_root_management.sql", "20261127_argos_domain_binding.sql", "20261127_argos_domain_operator.sql",
                         "20261128_argos_fleet_analytics.sql", "20261130_argos_operator_access.sql",
                         "20261130_argos_enterprise_registrar.sql"):
                db.execute(text((MIGRATIONS / name).read_text().strip().removeprefix("BEGIN;").removesuffix("COMMIT;").replace("public.users", "users")))
            cls.admin_id, cls.customer_id = uuid4(), uuid4()
            db.execute(text("""
                INSERT INTO users (id, name, email, password_hash, is_active, is_admin)
                VALUES (:admin, 'Admin', 'admin@example.invalid', 'mock', true, true),
                       (:customer, 'Cliente', 'cliente@example.invalid', 'mock', true, false)
            """), {"admin": cls.admin_id, "customer": cls.customer_id})
        cls.sessions = sessionmaker(bind=cls.engine)

    @classmethod
    def tearDownClass(cls):
        with cls.engine.begin() as db:
            db.execute(text(f'DROP SCHEMA "{cls.schema}" CASCADE'))
        cls.engine.dispose()

    def setUp(self):
        with self.sessions.begin() as db:
            db.execute(text(f'SET LOCAL search_path TO "{self.schema}"'))
            db.execute(text("""
                TRUNCATE argos_domain_root_events, argos_domain_publications, argos_v2_enterprise_authorizations,
                    argos_operations, argos_domain_reservations_v2
            """))

        def test_db():
            with self.sessions() as db:
                db.execute(text(f'SET search_path TO "{self.schema}"'))
                yield db

        app.dependency_overrides[get_db] = test_db
        self.addCleanup(app.dependency_overrides.pop, get_db)
        self.client = TestClient(app)
        self.admin = self.authorization(self.admin_id)
        self.customer = self.authorization(self.customer_id)

    @staticmethod
    def authorization(user_id):
        return {"Authorization": "Bearer " + create_access_token(str(user_id), timedelta(minutes=5))}

    def test_non_admin_cannot_access_contracts(self):
        for path in (BASE + "/inventory", BASE + "/publications", "/api/v1/admin/argos/bms"):
            self.assertEqual(self.client.get(path, headers=self.customer).status_code, 403)
        with patch("app.argos.admin_routes._list_bms", return_value=[]) as list_bms:
            self.assertEqual(self.client.get("/api/v1/admin/argos/bms", headers=self.admin).status_code, 200)
            list_bms.assert_called_once()

    def test_legacy_bm_writes_require_administrator(self):
        operation_id = uuid4()
        cases = (
            ("PATCH", "capacity", "_update_bm_message_capacity", {"message_capacity": 100}, {"message_capacity": 100}),
            ("POST", "discard", "_discard_bm", {"reason": "teste"}, SimpleNamespace(
                operation_id=operation_id, status="discarded", discard_reason="teste", discarded_at=None,
            )),
            ("POST", "verify", "_verify_bm", None, SimpleNamespace(operation_id=operation_id)),
        )
        for method, action, handler, payload, result in cases:
            path = f"/api/v1/admin/argos/bms/{operation_id}/{action}"
            with self.subTest(action=action), patch(f"app.argos.admin_routes.{handler}", return_value=result) as mocked:
                for headers, status in (({}, 401), ({"Authorization": "Bearer invalid"}, 401), (self.customer, 403)):
                    self.assertEqual(self.client.request(method, path, headers=headers, json=payload).status_code, status)
                mocked.assert_not_called()
                response = self.client.request(method, path, headers=self.admin, json=payload)
                self.assertEqual(response.status_code, 200)
                mocked.assert_called_once()
                self.assertEqual(mocked.call_args.kwargs["operation_id"], operation_id)

    def test_registration_reservation_publication_and_dns_retry(self):
        pub_id = str(uuid4())
        payload = {
            "id": pub_id, "root": ROOT, "slug": "Empresa Teste",
            "company": {"cnpj": "11.222.333/0001-81", "razao_social": "Empresa Teste"},
            "evidence_reference": "EVIDENCIA TESTE", "evidence_verified": True, "meta_tag": "abc123",
        }
        path = BASE + "/publications"
        action = path + "/" + pub_id
        target = f"empresa-teste.{ROOT}"
        binding = domain_binding.BindingTarget("mock", "account", "zone", target, None)
        linked = {"cert_id": None}

        def bind(_target):
            binding.existing = linked
            raise domain_binding.BindingError("retry", "Resposta indisponível")

        with patch.object(domain_only_routes, "approved_roots", return_value={ROOT}), patch.object(
            domain_only_routes, "collect_publication_inventory", side_effect=lambda *args, **kwargs: (set(), set())
        ), patch.object(domain_only_routes, "get_argos_sites_r2_client") as storage, patch.object(
            domain_only, "PublicHTTPSConnection"
        ) as probe, patch.object(domain_only_routes, "inspect_binding", return_value=binding), patch.object(
            domain_only_routes, "attach_binding", side_effect=bind
        ) as attach, patch.object(domain_only_routes.settings, "argos_sites_r2_bucket", domain_binding.BUCKET):
            invalid = self.client.post(path, headers=self.admin, json={**payload, "evidence_verified": False})
            self.assertEqual(invalid.status_code, 422, invalid.text)
            created = self.client.post(path, headers=self.admin, json=payload)
            self.assertEqual(created.status_code, 201, created.text)
            self.assertEqual(created.json()["status"], "reserved")
            self.assertEqual(created.json(), self.client.post(path, headers=self.admin, json=payload).json())
            duplicate = self.client.post(path, headers=self.admin, json={**payload, "id": str(uuid4())})
            self.assertEqual(duplicate.status_code, 409)
            inventory = self.client.get(BASE + "/inventory", headers=self.admin)
            self.assertEqual(inventory.json()[0]["available"], 9)
            self.assertEqual(self.client.get(BASE + "/companies", headers=self.admin).json()[0]["cnpj"], "11222333000181")
            storage.return_value.head_object.side_effect = ClientError(
                {"ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject"
            )
            prepared = self.client.post(action + "/publish", headers=self.admin)
            self.assertEqual(prepared.status_code, 200, prepared.text)
            self.assertEqual(prepared.json()["status"], "pending_https")
            self.assertIsNone(prepared.json()["url"])
            self.assertEqual(prepared.json()["binding_stage"], "retry")
            saved_metadata = storage.return_value.put_object.call_args.kwargs["Metadata"]
            storage.return_value.head_object.side_effect = None
            storage.return_value.head_object.return_value = {"Metadata": saved_metadata}
            probe.return_value.request.side_effect = OSError("DNS not ready")
            attach.side_effect = domain_binding.attach_binding
            first = self.client.post(action + "/publish", headers=self.admin)
            self.assertEqual(first.json()["binding_stage"], "certificate_pending")
            storage.return_value.put_object.assert_called_once()
            self.assertEqual(attach.call_count, 2)
            linked["cert_id"] = "certificate"
            waiting = self.client.post(action + "/revalidate", headers=self.admin)
            self.assertEqual(waiting.json()["binding_stage"], "https_pending")
            self.assertTrue(waiting.json()["binding_certificate_observed"])
            self.assertEqual(first.json()["status"], "pending_https")
            self.assertIsNone(first.json()["url"])
            self.assertIsNone(first.json()["meta_valid"])

            probe.return_value.request.side_effect = None
            headers = Message()
            headers["Content-Type"] = "text/html; charset=utf-8"
            public = probe.return_value.getresponse.return_value
            public.status = 200
            public.headers = headers
            stored_html = storage.return_value.put_object.call_args.kwargs["Body"]
            tag = b'<meta name="facebook-domain-verification" content="abc123">'
            self.assertIn(tag, stored_html)
            for replacement in (b"<!-- abc123 -->", tag.replace(b"abc123", b"abc123wrong")):
                with self.subTest(replacement=replacement):
                    public.read.return_value = stored_html.replace(tag, replacement)
                    checked = self.client.post(action + "/revalidate", headers=self.admin)
                    self.assertIsNone(checked.json()["url"])
                    self.assertEqual(checked.json()["binding_stage"], "meta_mismatch")
                    self.assertIs(checked.json()["meta_valid"], False)

            public.read.return_value = stored_html.replace(b"Empresa Teste", b"Conteudo alterado")
            wrong = self.client.post(action + "/revalidate", headers=self.admin)
            self.assertEqual(wrong.json()["binding_stage"], "content_mismatch")
            self.assertIsNone(wrong.json()["url"])
            public.read.return_value = stored_html
            verified = self.client.post(action + "/revalidate", headers=self.admin)
            self.assertIs(verified.json()["meta_valid"], True)
            self.assertEqual(verified.json()["url"], f"https://{target}/")
            probe.assert_called_with(target, timeout=5)
            self.assertEqual(probe.call_count, 6)
            record = next(row for row in self.client.get(path, headers=self.admin).json() if row["id"] == pub_id)
            self.assertEqual(record["status"], "published")
            with self.sessions.begin() as db:
                db.execute(text(f'SET LOCAL search_path TO "{self.schema}"'))
                db.execute(text("""
                    UPDATE argos_v2_enterprise_authorizations SET revoked_at = now()
                    WHERE operation_id = :id
                """), {"id": created.json()["operation_id"]})
            self.assertEqual(self.client.post(action + "/revalidate", headers=self.admin).status_code, 403)

    def test_reservation_reuses_cnpj_authorization_without_replacing_original(self):
        path = BASE + "/publications"
        lookup = BASE + "/companies/lookup"
        cnpj = "11.222.333/0001-81"
        payload = {
            "id": str(uuid4()), "root": ROOT, "slug": "empresa-inicial",
            "company": {"cnpj": cnpj, "razao_social": "Empresa Original"},
            "evidence_reference": "COMPROVACAO ORIGINAL", "evidence_verified": True,
        }

        def authorizations():
            with self.sessions.begin() as db:
                db.execute(text(f'SET LOCAL search_path TO "{self.schema}"'))
                return db.execute(text("""
                    SELECT id, operation_id, authorized_at, authorized_by_user_id, evidence_reference
                    FROM argos_v2_enterprise_authorizations
                """)).all()

        with patch.object(domain_only_routes, "approved_roots", return_value={ROOT}), patch.object(
            domain_only_routes, "collect_publication_inventory", side_effect=lambda *args, **kwargs: (set(), set())
        ):
            self.assertEqual(self.client.post(lookup, json={"cnpj": cnpj}).status_code, 401)
            self.assertEqual(self.client.post(lookup, headers=self.customer, json={"cnpj": cnpj}).status_code, 403)
            self.assertEqual(self.client.post(lookup, headers=self.admin, json={"cnpj": "00000000000000"}).status_code, 422)
            self.assertEqual(self.client.post(lookup, headers=self.admin, json={"cnpj": cnpj}).json()["status"], "missing")
            no_evidence = {**payload, "evidence_reference": None, "evidence_verified": False}
            self.assertEqual(self.client.post(path, headers=self.admin, json=no_evidence).status_code, 422)
            self.assertEqual(authorizations(), [])

            initial = self.client.post(path, headers=self.admin, json=payload)
            self.assertEqual(initial.status_code, 201, initial.text)
            original = authorizations()
            company = self.client.post(lookup, headers=self.admin, json={"cnpj": cnpj}).json()
            self.assertEqual(company["status"], "authorized")
            self.assertEqual(company["company"]["id"], initial.json()["operation_id"])
            self.assertNotIn("evidence_reference", company["company"])

            reuse = {
                **no_evidence, "id": str(uuid4()), "slug": "empresa-reutilizada",
                "company": {**payload["company"], "cnpj": "11222333000181", "razao_social": "Nome divergente"},
            }
            response = self.client.post(path, headers=self.admin, json=reuse)
            self.assertEqual(response.status_code, 201, response.text)
            self.assertEqual(response.json()["operation_id"], initial.json()["operation_id"])
            self.assertEqual(authorizations(), original)
            with self.sessions.begin() as db:
                db.execute(text(f'SET LOCAL search_path TO "{self.schema}"'))
                html = db.scalar(text("SELECT html FROM argos_domain_publications WHERE id = :id"), {"id": reuse["id"]})
                self.assertIn("Empresa Original", html)
                self.assertNotIn("Nome divergente", html)
                db.execute(text("UPDATE argos_v2_enterprise_authorizations SET revoked_at = now()"))

            self.assertEqual(self.client.post(lookup, headers=self.admin, json={"cnpj": cnpj}).json()["status"], "requires_review")
            denied = self.client.post(path, headers=self.admin, json={**payload, "id": str(uuid4()), "slug": "empresa-revogada"})
            self.assertEqual(denied.status_code, 409)
            self.assertEqual(authorizations(), original)

    def test_root_management_requires_evidence_and_preserves_existing_reservations(self):
        root = "nucleodepaginasbr.com"
        zone = {"name": root, "status": "active", "id": "existing-zone"}
        management = BASE + "/roots"
        actions = management + "/" + root
        publications = BASE + "/publications"
        approval = {"verified": True, "evidence_reference": "Contrato ref 12345"}
        payload = {
            "id": str(uuid4()), "root": root, "slug": "empresa-gerenciamento",
            "company": {"cnpj": "11.222.333/0001-81", "razao_social": "Empresa Teste"},
            "evidence_reference": "EVIDENCIA EMPRESARIAL", "evidence_verified": True,
        }

        def available_inventory(queried_root, roots, classifier, *, expected_zone_id, **kwargs):
            if expected_zone_id and zone["id"] != expected_zone_id:
                raise RuntimeError("Zona diferente")
            return set(), set()

        with patch.object(domain_only_routes, "approved_roots", return_value={ROOT}), patch.object(
            domain_only_routes, "list_publication_zones", return_value=[zone],
        ), patch.object(domain_only_routes, "publication_zone", return_value=zone), patch.object(
            domain_only_routes, "collect_publication_inventory", side_effect=available_inventory
        ), patch.object(domain_only_routes, "get_argos_sites_r2_client") as storage:
            for path in (management, actions + "/capacity"):
                self.assertEqual(self.client.get(path).status_code, 401)
                self.assertEqual(self.client.get(path, headers=self.customer).status_code, 403)
            for action in ("evidence", "enable", "disable"):
                self.assertEqual(self.client.put(actions + "/" + action, json={}).status_code, 401)
                self.assertEqual(self.client.put(actions + "/" + action, headers=self.customer, json={}).status_code, 403)
            self.assertEqual(self.client.get(management, headers=self.admin).json()[0]["authorization"], "pending")
            self.assertEqual(self.client.get(actions + "/capacity", headers=self.admin).json()["available"], 10)
            self.assertEqual(self.client.post(publications, headers=self.admin, json=payload).status_code, 422)
            self.assertEqual(self.client.put(actions + "/enable", headers=self.admin, json=approval).status_code, 409)
            evidence = self.client.put(actions + "/evidence", headers=self.admin, json={"reference": approval["evidence_reference"]})
            self.assertEqual(evidence.status_code, 200)
            self.assertEqual(self.client.post(publications, headers=self.admin, json=payload).status_code, 422)
            self.assertEqual(self.client.put(actions + "/enable", headers=self.admin, json={**approval, "verified": False}).status_code, 409)
            zone["status"] = "pending"
            self.assertEqual(self.client.put(actions + "/enable", headers=self.admin, json=approval).status_code, 409)
            zone["status"] = "active"
            zone["id"] = "transferred-zone"
            self.assertEqual(self.client.put(actions + "/enable", headers=self.admin, json=approval).status_code, 409)
            zone["id"] = "existing-zone"
            self.assertEqual(self.client.put(actions + "/enable", headers=self.admin, json=approval).status_code, 200)
            self.assertTrue(self.client.get(management, headers=self.admin).json()[0]["accepts_reservations"])
            created = self.client.post(publications, headers=self.admin, json=payload)
            self.assertEqual(created.status_code, 201, created.text)
            zone["id"] = "transferred-zone"
            replacement = {**payload, "id": str(uuid4()), "slug": "outra"}
            self.assertEqual(self.client.post(publications, headers=self.admin, json=replacement).status_code, 503)
            zone["id"] = "existing-zone"
            self.assertEqual(self.client.put(actions + "/disable", headers=self.admin).status_code, 200)
            self.assertFalse(self.client.get(management, headers=self.admin).json()[0]["accepts_reservations"])
            self.assertEqual(self.client.post(publications, headers=self.admin, json=replacement).status_code, 422)
            self.assertEqual(self.client.post(publications, headers=self.admin, json=payload).json(), created.json())
            self.assertEqual(self.client.get(publications, headers=self.admin).json(), [created.json()])
            storage.return_value.head_object.side_effect = ClientError({"ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject")
            published = self.client.post(publications + "/" + payload["id"] + "/publish", headers=self.admin)
            self.assertEqual(published.json()["status"], "reserved")
            self.assertEqual(published.json()["binding_stage"], "conflict")
            storage.assert_not_called()

    def test_domain_operator_is_scoped_and_cannot_approve_authorizations(self):
        operator = uuid4()
        with self.sessions.begin() as db:
            db.execute(text(f'SET LOCAL search_path TO "{self.schema}"'))
            db.execute(text("""
                INSERT INTO users (id, name, email, password_hash, is_active, is_admin, can_operate_argos_domains)
                VALUES (:id, 'Operador', 'operador@example.com', :password, true, false, true)
            """), {"id": operator, "password": hash_password("current-fixture-password")})
        headers = self.authorization(operator)
        profile = self.client.get("/api/v1/auth/me", headers=headers).json()
        self.assertFalse(profile["is_admin"])
        self.assertTrue(profile["can_operate_argos_domains"])
        changed = self.client.patch("/api/v1/client/profile/password", headers=headers, json={
            "current_password": "current-fixture-password", "new_password": "new-fixture-password",
        })
        self.assertEqual(changed.status_code, 200, changed.text)
        login = self.client.post("/api/v1/auth/login", json={
            "email": "operador@example.com", "password": "new-fixture-password",
        })
        self.assertEqual(login.status_code, 200, login.text)
        self.assertEqual(self.client.get(BASE + "/publications", headers=headers).status_code, 200)
        for path in (BASE + "/roots", BASE + f"/roots/{ROOT}/capacity", "/api/v1/admin/argos/bms", "/api/v1/admin/argos/operations"):
            self.assertEqual(self.client.get(path, headers=headers).status_code, 403)
        self.assertEqual(self.client.put(
            BASE + f"/roots/{ROOT}/enable", headers=headers,
            json={"verified": True, "evidence_reference": "Comprovacao"},
        ).status_code, 403)

        fleet = "/api/v1/admin/argos/fleet"
        for path in ("/api/v1/admin/dashboard", "/api/v1/admin/users", "/api/v1/admin/settings",
                     "/api/v1/client/dashboard", "/api/v1/client/profile"):
            self.assertEqual(self.client.get(path, headers=headers).status_code, 403)
        self.assertEqual(self.client.patch("/api/v1/admin/settings/profile", headers=headers,
                                           json={"is_admin": True}).status_code, 403)
        self.assertEqual(self.client.post(fleet + "/evidence", headers=headers, json={}).status_code, 403)
        self.assertEqual(self.client.get(fleet + "/worker", headers=headers).status_code, 200)
        started = self.client.post(fleet + "/audits", headers=headers)
        self.assertEqual(started.status_code, 201, started.text)
        shared = self.client.get(fleet + "/audits", headers=self.admin)
        self.assertIn(started.json()["id"], {audit["id"] for audit in shared.json()})
        self.assertEqual(self.client.get(fleet + "/audits/" + started.json()["id"], headers=headers).status_code, 200)

        path = BASE + "/publications"
        data = {
            "id": str(uuid4()), "root": ROOT, "slug": "empresa-teste",
            "company": {"cnpj": "11.222.333/0001-81", "razao_social": "Empresa Teste"},
            "evidence_reference": "EVIDENCIA ADMINISTRATIVA", "evidence_verified": True,
        }
        with patch.object(domain_only_routes, "approved_roots", return_value={ROOT}), patch.object(
            domain_only_routes, "collect_publication_inventory", side_effect=lambda *args, **kwargs: (set(), set())
        ):
            self.assertEqual(self.client.post(path, headers=headers, json=data).status_code, 403)
            initial = self.client.post(path, headers=self.admin, json=data)
            self.assertEqual(initial.status_code, 201, initial.text)
            allowed = self.client.post(path, headers=headers, json={
                "id": str(uuid4()), "root": ROOT, "slug": "empresa-operador",
                "operation_id": initial.json()["operation_id"],
            })
            self.assertEqual(allowed.status_code, 201, allowed.text)
        with self.sessions.begin() as db:
            db.execute(text(f'SET LOCAL search_path TO "{self.schema}"'))
            tracked = db.execute(text("SELECT action FROM argos_operator_actions WHERE actor_id = :id"),
                                 {"id": operator}).scalars().all()
            self.assertEqual(set(tracked), {"FLEET_AUDIT_REQUESTED", "DOMAIN_RESERVED"})


    def test_scoped_registrar_can_reserve_with_document_and_records_author(self):
        operator = uuid4()
        with self.sessions.begin() as db:
            db.execute(text(f'SET LOCAL search_path TO "{self.schema}"'))
            db.execute(text("""
                INSERT INTO users(id,name,email,password_hash,is_active,is_admin,can_operate_argos_domains,
                                  can_register_argos_enterprise_authorizations)
                VALUES (:id,'Registrador','registrador@example.com','mock',true,false,true,true)
            """), {"id": operator})
        headers = self.authorization(operator)
        profile = self.client.get("/api/v1/auth/me", headers=headers).json()
        self.assertTrue(profile["can_register_argos_enterprise_authorizations"])
        self.assertFalse(profile["is_admin"])
        action = BASE + "/publications"
        data = {
            "id": str(uuid4()), "root": ROOT, "slug": "autorizacao-operador",
            "company": {"cnpj": "12.345.678/0001-95", "razao_social": "Empresa de teste"},
        }
        with patch.object(domain_only_routes, "approved_roots", return_value={ROOT}), patch.object(
            domain_only_routes, "collect_publication_inventory", return_value=(set(), set())
        ):
            self.assertEqual(self.client.post(action, headers=headers, json=data).status_code, 422)
            data["evidence_reference"] = "DOCUMENTO FIXTURE REGISTRADOR"
            self.assertEqual(self.client.post(action, headers=headers, json=data).status_code, 422)
            data["evidence_verified"] = True
            result = self.client.post(action, headers=headers, json=data)
            self.assertEqual(result.status_code, 201, result.text)
            self.assertEqual(self.client.post(action, headers=headers, json=data).status_code, 201)
        cid = result.json()["operation_id"]
        with self.sessions.begin() as db:
            db.execute(text(f'SET LOCAL search_path TO "{self.schema}"'))
            authorization = db.execute(text("""
                SELECT a.authorized_by_user_id,op.company_name,a.cnpj,a.evidence_reference,a.authorized_at
                FROM argos_v2_enterprise_authorizations a JOIN argos_operations op ON op.id=a.operation_id
                WHERE a.operation_id=:id
            """), {"id": cid}).one()
            self.assertEqual(tuple(authorization)[:4], (
                operator, "Empresa de teste", "12345678000195", data["evidence_reference"],
            ))
            self.assertIsNotNone(authorization.authorized_at)
            actions = db.execute(text("SELECT action FROM argos_operator_actions WHERE actor_id=:id"),
                                 {"id": operator}).scalars().all()
            self.assertCountEqual(actions, ["ENTERPRISE_AUTHORIZATION_REGISTERED", "DOMAIN_RESERVED"])
        for path in ("/api/v1/admin/dashboard", "/api/v1/admin/users", "/api/v1/admin/settings", BASE + "/roots"):
            self.assertEqual(self.client.get(path, headers=headers).status_code, 403)

    def test_two_operators_cannot_reserve_the_same_hostname(self):
        self.assert_concurrent_reservation("mesmo-host", "mesmo-host", external_occupied=0, conflict="ocupado")

    def test_two_operators_cannot_exceed_root_capacity(self):
        self.assert_concurrent_reservation("ultima-vaga-a", "ultima-vaga-b", external_occupied=8, conflict="capacidade")

    def assert_concurrent_reservation(self, first_slug, second_slug, *, external_occupied, conflict):
        other_admin = uuid4()
        with self.sessions.begin() as db:
            db.execute(text(f'SET LOCAL search_path TO "{self.schema}"'))
            db.execute(text("""
                INSERT INTO users (id, name, email, password_hash, is_active, is_admin)
                VALUES (:id, 'Outro admin', :email, 'mock', true, true)
            """), {"id": other_admin, "email": f"{other_admin}@example.invalid"})
        old_lock = domain_only_routes.lock
        barrier = Barrier(2, timeout=8)
        external = {f"externa-{i}.{ROOT}" for i in range(external_occupied)}
        path = BASE + "/publications"
        with patch.object(domain_only_routes, "approved_roots", return_value={ROOT}), patch.object(
            domain_only_routes, "collect_publication_inventory",
            side_effect=lambda *args, **kwargs: (set(external), set(external)),
        ):
            initial = self.client.post(path, headers=self.admin, json={
                "id": str(uuid4()), "root": ROOT, "slug": "cadastro-inicial",
                "company": {"cnpj": "11.222.333/0001-81", "razao_social": "Empresa Teste"},
                "evidence_reference": "EVIDENCIA EXISTENTE", "evidence_verified": True,
            })
            self.assertEqual(initial.status_code, 201, initial.text)
            operation = initial.json()["operation_id"]

            def root_lock(db, key):
                if key == ROOT:
                    barrier.wait()
                old_lock(db, key)

            def reserve(slug, headers):
                return TestClient(app).post(path, headers=headers, json={
                    "id": str(uuid4()), "root": ROOT, "slug": slug, "operation_id": operation,
                })

            with patch.object(domain_only_routes, "lock", side_effect=root_lock), ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(reserve, first_slug, self.admin)
                second = pool.submit(reserve, second_slug, self.authorization(other_admin))
                responses = [first.result(timeout=15), second.result(timeout=15)]
            self.assertEqual(sorted(response.status_code for response in responses), [201, 409])
            rejected = next(response for response in responses if response.status_code == 409)
            self.assertIn(conflict, rejected.json()["detail"])
            history = self.client.get(path, headers=self.admin).json()
            self.assertEqual(len(history), 2)
            occupied = self.client.get(BASE + "/inventory", headers=self.admin).json()[0]
            self.assertEqual(occupied["occupied"], external_occupied + 2)
            self.assertEqual(occupied["available"], 10 - external_occupied - 2)

    def test_root_capacity_excludes_technical_dns_and_preserves_existing_reservation(self):
        records = [{"name": f"empresa{i}.{ROOT}", "type": "A"} for i in range(9)]
        records.extend([
            {"name": f"mail.{ROOT}", "type": "A"},
            {"name": f"selector._domainkey.{ROOT}", "type": "TXT"},
        ])
        cloud = {
            "/zones": [{"name": ROOT, "status": "active", "id": "zone", "account": {"id": "account"}}],
            "/zones/zone/dns_records": records,
            "/accounts/account/pages/projects": [],
        }
        payload = {
            "id": str(uuid4()), "root": ROOT, "slug": "ultima-vaga",
            "company": {"cnpj": "04.252.011/0001-10", "razao_social": "Empresa Capacidade"},
            "evidence_reference": "EVIDENCIA CAPACIDADE", "evidence_verified": True,
        }
        path = BASE + "/publications"
        with patch.object(domain_only_routes, "approved_roots", return_value={ROOT}), patch(
            "app.argos.domain_inventory_cloudflare_v2._token", return_value="mock"
        ), patch(
            "app.argos.domain_inventory_cloudflare_v2._get",
            side_effect=lambda token, route, params: {"result": cloud[route]},
        ):
            self.assertEqual(self.client.get(BASE + "/inventory", headers=self.admin).json()[0]["available"], 1)
            created = self.client.post(path, headers=self.admin, json=payload)
            self.assertEqual(created.status_code, 201, created.text)
            for expected in (10, 11):
                with self.subTest(occupied=expected):
                    root = self.client.get(BASE + "/inventory", headers=self.admin).json()[0]
                    self.assertEqual((root["capacity"], root["occupied"], root["available"]), (10, expected, 0))
                    rejected = self.client.post(path, headers=self.admin, json={
                        **payload, "id": str(uuid4()), "slug": "sem-vaga",
                    })
                    self.assertEqual(rejected.status_code, 409)
                    self.assertIn("capacidade", rejected.json()["detail"])
                    retry = self.client.post(path, headers=self.admin, json=payload)
                    self.assertEqual(retry.json(), created.json())
                records.append({"name": f"externa{expected}.{ROOT}", "type": "A"})
            history = self.client.get(path, headers=self.admin).json()
            self.assertIn(created.json(), history)
            self.assertNotIn(f"sem-vaga.{ROOT}", {row["hostname"] for row in history})
