import io
import json
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError

from app.argos import domain_binding as binding

ROOT = "empresabra.com"
HOST = "empresa." + ROOT
ROW = {"hostname": HOST, "root_domain": ROOT, "root_zone_id": "zone"}


class CustomDomainTest(TestCase):
    def setUp(self):
        self.domains, self.routes, self.dns, self.pages = [], [], [], set()
        self.zone = {"status": "active", "id": "zone", "account": {"id": "account"}}
        patches = (
            patch.object(binding, "_token", return_value="mock"),
            patch.object(binding, "publication_zone", return_value=self.zone),
            patch.object(binding, "_get", return_value={"result": {"bindings": [
                {"type": "r2_bucket", "name": binding.BINDING, "bucket_name": binding.BUCKET}
            ]}}),
            patch.object(binding, "publication_page_hosts", return_value=self.pages),
            patch.object(binding, "_entries", side_effect=self.entries),
        )
        for mock in patches:
            mock.start()
            self.addCleanup(mock.stop)

    def entries(self, token, path, query=None):
        if path.endswith("/domains"):
            return iter(self.domains)
        if path.endswith("/routes"):
            return iter(self.routes)
        return iter(self.dns)

    def test_rejects_dns_pages_custom_domain_routes_and_zone_changes(self):
        cases = (
            (self.dns, {"name": HOST}, "DNS"),
            (self.dns, {"name": "*." + ROOT}, "DNS"),
            (self.domains, {"hostname": HOST, "service": "other"}, "Custom Domain"),
            (self.routes, {"pattern": f"https://*.{ROOT}/private*", "script": "other"}, "Workers Route"),
            (self.routes, {"pattern": f"{HOST}/*"}, "Workers Route"),
        )
        for collection, entry, message in cases:
            with self.subTest(entry=entry):
                collection.append(entry)
                with self.assertRaisesRegex(binding.BindingError, message):
                    binding.inspect_binding(ROW, allow_existing=True)
                collection.clear()
        self.pages.add(HOST)
        with self.assertRaisesRegex(binding.BindingError, "Pages"):
            binding.inspect_binding(ROW, allow_existing=True)
        self.pages.clear()
        self.zone["id"] = "another-zone"
        with self.assertRaisesRegex(binding.BindingError, "autorizada"):
            binding.inspect_binding(ROW, allow_existing=True)

    def test_put_then_matching_binding_is_reused_without_second_write(self):
        target = binding.inspect_binding(ROW, allow_existing=False)
        domain = {"hostname": HOST, "service": binding.WORKER, "enabled": True, "zone_id": "zone", "cert_id": None}
        body = {"success": True, "result": domain}
        with patch.object(binding, "urlopen", return_value=io.BytesIO(json.dumps(body).encode())) as put:
            self.assertEqual(binding.attach_binding(target), domain)
            request = put.call_args.args[0]
            self.assertEqual(request.method, "PUT")
            self.assertTrue(request.full_url.endswith("/workers/domains"))
            self.assertEqual(json.loads(request.data)["hostname"], HOST)
            self.domains.append(domain)
            with self.assertRaisesRegex(binding.BindingError, "não pode ser adotado"):
                binding.inspect_binding(ROW, allow_existing=False)
            self.assertEqual(binding.attach_binding(binding.inspect_binding(ROW, allow_existing=True)), domain)
            put.assert_called_once()

    def test_classifies_permission_and_temporary_failures(self):
        target = binding.inspect_binding(ROW, allow_existing=False)
        for error, stage in (
            (HTTPError("mock", 403, "forbidden", {}, None), "permission"),
            (HTTPError("mock", 412, "conflict", {}, None), "conflict"),
            (TimeoutError(), "retry"),
        ):
            with self.subTest(stage=stage), patch.object(binding, "urlopen", side_effect=error):
                with self.assertRaises(binding.BindingError) as result:
                    binding.attach_binding(target)
                self.assertEqual(result.exception.stage, stage)
                if stage == "permission":
                    self.assertIn("Workers Routes Write", str(result.exception))
