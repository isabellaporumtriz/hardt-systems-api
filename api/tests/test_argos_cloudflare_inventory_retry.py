import io
import json
import socket
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from app.argos import domain_inventory_cloudflare_v2 as inventory
from app.argos.domain_reservations_v2 import ReservationV2Error


class CloudflareInventoryRetryTest(TestCase):
    def success(self):
        return io.BytesIO(json.dumps({"success": True, "result": []}).encode())

    def error(self, status, headers=None):
        return HTTPError("mock", status, "", headers or {}, None)

    def test_rate_limit_and_server_errors_retry_with_backoff(self):
        with patch.object(inventory, "urlopen", side_effect=[
            self.error(429, {"Retry-After": "4"}), self.error(522), self.success(),
        ]) as request, patch.object(inventory, "sleep") as sleep:
            self.assertEqual(inventory._get("mock", "/zones")["result"], [])
            self.assertEqual(request.call_count, 3)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [4, 1.0])

    def test_retry_after_http_date_is_respected(self):
        future = datetime.now(timezone.utc) + timedelta(seconds=8)
        header = format_datetime(future, usegmt=True)
        delay = inventory._retry_delay(self.error(503, {"Retry-After": header}), 1)
        self.assertGreater(delay, 6)
        self.assertLessEqual(delay, 8)

    def test_permission_and_long_retry_after_stop_without_retry(self):
        for failure in (self.error(403), self.error(429, {"Retry-After": "120"})):
            with self.subTest(status=failure.code), patch.object(
                inventory, "urlopen", side_effect=failure
            ) as request, patch.object(inventory, "sleep") as sleep:
                with self.assertRaises(HTTPError) as error:
                    inventory._get("mock", "/accounts/account/pages/projects", {"page": 7})
                self.assertEqual(error.exception.argos_inventory_context, f"pages/projects, página 7: HTTP {failure.code}")
                request.assert_called_once()
                sleep.assert_not_called()

    def test_temporary_dns_and_timeout_retry(self):
        dns = URLError(socket.gaierror(socket.EAI_AGAIN, "temporary"))
        with patch.object(inventory, "urlopen", side_effect=[dns, TimeoutError(), self.success()]), patch.object(
            inventory, "sleep"
        ) as sleep:
            inventory._get("mock", "/zones")
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.5, 1.0])

    def test_all_attempts_fail_without_returning_partial_data(self):
        with patch.object(inventory, "urlopen", side_effect=TimeoutError()) as request, patch.object(
            inventory, "sleep"
        ):
            with self.assertRaises(TimeoutError) as error:
                inventory._get("mock", "/zones")
            self.assertEqual(error.exception.argos_inventory_context, "zones, página 1: TimeoutError")
            self.assertEqual(request.call_count, 3)

    def test_invalid_pages_count_is_reported_and_fails_closed(self):
        with patch.object(inventory, "_get", return_value={
            "result": [{"name": "limited"}], "result_info": {"page": 1, "total_count": 2},
        }):
            with self.assertRaisesRegex(ReservationV2Error, "pages/projects, página 1.*1 de 2"):
                list(inventory._entries("mock", "/accounts/account/pages/projects"))
