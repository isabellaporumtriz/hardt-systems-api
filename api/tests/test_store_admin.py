from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.auth.dependencies import get_current_admin
from app.core.database import get_db
from app.core.security import create_access_token
from app.store_admin import routes


class StoreAdminTest(TestCase):
    def setUp(self):
        self.admin, self.operator, self.customer = uuid4(), uuid4(), uuid4()
        app = FastAPI()
        app.include_router(routes.router)
        existing = APIRouter(dependencies=[Depends(get_current_admin)])

        @existing.get("/existing-admin")
        def existing_admin():
            return {"ok": True}

        app.include_router(existing)
        app.dependency_overrides[get_db] = lambda: None
        identity = patch("app.auth.dependencies.get_user_by_id", side_effect=lambda db, uid: SimpleNamespace(
            id=uid, is_active=True, is_admin=uid == self.admin, can_operate_argos_domains=uid == self.operator,
        ))
        identity.start()
        self.addCleanup(identity.stop)
        self.http = TestClient(app)
        self.path = "/admin/hardt-store/customers"

    def headers(self, user):
        return {"Authorization": f"Bearer {create_access_token(str(user))}"}

    def config(self, token):
        self.enterContext(patch.object(routes.settings, "hardt_store_admin_url", "https://fixture.example"))
        self.enterContext(patch.object(routes.settings, "hardt_store_admin_read_token", token))

    def upstream(self, handler):
        factory = httpx.AsyncClient
        return self.enterContext(patch.object(routes.httpx, "AsyncClient", side_effect=lambda **kwargs:
            factory(transport=httpx.MockTransport(handler), **kwargs)
        ))

    def test_auth_and_existing_admin_permission(self):
        self.config(SecretStr("fixture-" * 6))
        upstream = self.upstream(lambda request: self.fail("unexpected upstream call"))
        self.assertEqual(self.http.get(self.path).status_code, 401)
        for role in (self.operator, self.customer):
            self.assertEqual(self.http.get(self.path, headers=self.headers(role)).status_code, 403)
            self.assertEqual(self.http.get("/existing-admin", headers=self.headers(role)).status_code, 403)
        self.assertEqual(self.http.get("/existing-admin", headers=self.headers(self.admin)).status_code, 200)
        upstream.assert_not_called()

    def test_missing_token(self):
        self.config(None)
        self.assertEqual(self.http.get(self.path, headers=self.headers(self.admin)).status_code, 503)

    def test_allowed_read_filters_and_data_projection(self):
        self.config(SecretStr("fixture-" * 6))

        def reply(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/api/internal/admin/store/customers")
            self.assertEqual(dict(request.url.params), {"q": "ana", "page": "2", "limit": "5"})
            self.assertEqual(request.headers["Authorization"], "Bearer " + "fixture-" * 6)
            return httpx.Response(200, json={
                "items": [{"id": "test", "name": "Ana", "email": "ana@example.test", "order_count": 2,
                           "password_hash": "must-not-leak", "phone": "private"}],
                "page": 2, "limit": 5, "has_more": False,
            })

        self.upstream(reply)
        headers = self.headers(self.admin)
        response = self.http.get(self.path, params={"q": "ana", "page": 2, "limit": 5}, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["items"], [{"id": "test", "name": "Ana", "email": "ana@example.test", "order_count": 2}])
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")
        self.assertEqual(self.http.post(self.path, headers=headers).status_code, 405)
        self.assertEqual(self.http.get(self.path, params={"forward_url": "https://invalid.test"}, headers=headers).status_code, 400)

    def test_upstream_rejected_timeout_redirect_and_validation_are_sanitized(self):
        self.config(SecretStr("fixture-" * 6))
        outcomes = iter((401, 503, 302, 400, 0))

        def reply(request):
            status = next(outcomes)
            if not status:
                raise httpx.ReadTimeout("fixture internal details")
            return httpx.Response(status, text="fixture internal details", headers={"Location": "https://invalid.test"})

        self.upstream(reply)
        for status in (503, 503, 503, 400, 503):
            response = self.http.get(self.path, headers=self.headers(self.admin))
            self.assertEqual(response.status_code, status)
            self.assertNotIn("internal details", response.text)


    def test_full_read_contract_over_loopback(self):
        import os
        from urllib.parse import urlsplit

        origin = os.environ.get("HARDT_STORE_CONTRACT_FIXTURE_URL")
        if origin is None:
            self.skipTest("Run from the disposable Hardt Store contract fixture")
        self.assertEqual(urlsplit(origin).hostname, "127.0.0.1")
        token = SecretStr(os.environ["HARDT_STORE_CONTRACT_FIXTURE_TOKEN"])
        self.enterContext(patch.object(routes.settings, "hardt_store_admin_url", origin))
        self.enterContext(patch.object(routes.settings, "hardt_store_admin_read_token", token))
        auth = self.headers(self.admin)
        self.assertEqual(self.http.get(self.path).status_code, 401)
        self.assertEqual(self.http.get(self.path, headers=self.headers(self.customer)).status_code, 403)

        resources = {
            "overview": ("", "reconciliation_alerts"),
            "customers": ("?q=ana", "email"),
            "orders": ("", "order_number"),
            "catalog": ("?status=ACTIVE", "price_cents"),
            "payments": ("?provider=mercadopago&reconciliation=REVIEW", "review_reason"),
            "reservations": ("?reconciliation=REVIEW", "expires_at"),
            "inventory": ("?status=RESERVED", "business_id"),
            "financial-events": ("?provider=asaas&q=unlinked-event", "order_id"),
            "access": ("", "requested_scope"),
        }
        for resource, (query, field) in resources.items():
            with self.subTest(resource=resource):
                path = "/admin/hardt-store/" + resource + query
                response = self.http.get(path, headers=auth)
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("private-", response.text)
                self.assertNotIn(token.get_secret_value(), response.text)
                data = response.json()
                if resource == "overview":
                    self.assertIn(field, data)
                else:
                    self.assertTrue(data["items"])
                    self.assertIn(field, data["items"][0])
                    if resource == "financial-events":
                        self.assertIsNone(data["items"][0]["order_id"])
