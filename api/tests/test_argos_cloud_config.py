from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from app.argos import domain_inventory_cloudflare_v2 as inventory
from app.argos.domain_reservations_v2 import ReservationV2Error
from app.core.config import Settings
from app.main import app


class ArgosCloudConfigTest(TestCase):
    def test_linux_uses_backend_secret_without_invoking_keychain(self):
        with patch.object(inventory.settings, "argos_cloudflare_api_token", SecretStr("mock-value")), patch.object(
            inventory.sys, "platform", "linux"
        ), patch.object(inventory, "run") as keychain:
            self.assertEqual(inventory._token(), "mock-value")
            keychain.assert_not_called()

    def test_linux_without_secret_fails_closed(self):
        with patch.object(inventory.settings, "argos_cloudflare_api_token", None), patch.object(
            inventory.sys, "platform", "linux"
        ), patch.object(inventory, "run") as keychain:
            with self.assertRaisesRegex(ReservationV2Error, "ARGOS_CLOUDFLARE_API_TOKEN"):
                inventory._token()
            keychain.assert_not_called()

    def test_cors_setting_accepts_explicit_https_and_rejects_wildcards(self):
        kwargs = {"database_url": "postgresql://example.invalid/test", "secret_key": "mock",
                  "license_encryption_key": "mock", "_env_file": None}
        self.assertEqual(
            Settings(**kwargs, cors_allowed_origins=["https://admin.example.invalid"]).cors_allowed_origins,
            ["https://admin.example.invalid"],
        )
        for origin in ("*", "https://*.example.invalid", "http://admin.example.invalid", "https://admin.example.invalid/path"):
            with self.subTest(origin=origin), self.assertRaises(ValidationError):
                Settings(**kwargs, cors_allowed_origins=[origin])

    def test_portal_and_existing_console_origins_pass_preflight(self):
        client = TestClient(app)
        for origin, code in (
            ("https://admin.hardtsystems.com", 400),
            ("https://hardt-admin.vercel.app", 200),
            ("https://portal.hardtsystems.com", 200),
            ("https://example.invalid", 400),
        ):
            with self.subTest(origin=origin):
                response = client.options("/api/v1/admin/argos/domains/inventory", headers={
                    "Origin": origin,
                    "Access-Control-Request-Method": "GET",
                    "Access-Control-Request-Headers": "authorization",
                })
                self.assertEqual(response.status_code, code)
                self.assertEqual(response.headers.get("access-control-allow-origin"), origin if code == 200 else None)
