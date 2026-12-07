"""Tests for databricks-workspace-active.py.

The check must stop a job only for a paused workspace, which Databricks
reports with `denyReason: INACTIVE`. Any other error must reach the tests,
because the tests report it more precisely.

Run: python3 test_databricks_workspace_active.py
"""

import contextlib
import http.server
import importlib.util
import io
import json
import os
import pathlib
import tempfile
import threading
import unittest
import urllib.error
from unittest import mock

spec = importlib.util.spec_from_file_location(
    "databricks_workspace_active",
    pathlib.Path(__file__).parent / "databricks-workspace-active.py",
)
assert spec and spec.loader
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)

is_paused = probe.is_paused


def gatekeeper(deny_reason: str, domain: str = "resource-gatekeeper") -> str:
    # The body a paused workspace returned to the warehouse start call, with
    # its identifiers removed.
    return json.dumps(
        {
            "error_code": "BAD_REQUEST",
            "message": "Cannot create the resource, please try again later.",
            "details": [
                {
                    "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                    "reason": "DENY_NEW_AND_EXISTING_RESOURCES",
                    "domain": domain,
                    "metadata": {"scope": "WorkspaceId(1)", "denyReason": deny_reason},
                },
                {
                    "@type": "type.googleapis.com/google.rpc.RequestInfo",
                    "request_id": "0",
                    "serving_data": "",
                },
            ],
        }
    )


class IsPausedTest(unittest.TestCase):
    def test_an_inactive_workspace_is_paused(self):
        self.assertTrue(is_paused(400, gatekeeper("INACTIVE")))

    def test_another_gatekeeper_refusal_is_not_a_pause(self):
        # A quota refusal, for example, is not fixed by signing in.
        self.assertFalse(is_paused(400, gatekeeper("QUOTA_EXCEEDED")))

    def test_inactive_from_another_service_is_not_a_pause(self):
        self.assertFalse(is_paused(400, gatekeeper("INACTIVE", domain="other")))

    def test_the_message_alone_is_not_a_pause(self):
        body = json.dumps(
            {
                "error_code": "BAD_REQUEST",
                "message": "Cannot create the resource, please try again later.",
            }
        )
        self.assertFalse(is_paused(400, body))

    def test_a_started_warehouse_is_not_paused(self):
        self.assertFalse(is_paused(200, "{}"))

    def test_an_auth_failure_is_not_a_pause(self):
        self.assertFalse(is_paused(403, gatekeeper("INACTIVE")))

    def test_an_unexpected_body_is_not_a_pause(self):
        for body in [
            "<html>Bad Request</html>",
            "[]",
            "null",
            json.dumps({"details": None}),
            json.dumps({"details": "x"}),
            json.dumps({"details": [None, "x"]}),
            json.dumps(
                {"details": [{"domain": "resource-gatekeeper", "metadata": "x"}]}
            ),
        ]:
            with self.subTest(body=body):
                self.assertFalse(is_paused(400, body))


class OutcomeTest(unittest.TestCase):
    """Only a paused workspace fails the job; anything else lets the tests run."""

    host = "https://example.cloud.databricks.com"

    def test_a_paused_workspace_fails_with_the_sign_in_command(self):
        code, annotation = probe.outcome(400, gatekeeper("INACTIVE"), self.host)
        self.assertEqual(code, 1)
        self.assertTrue(annotation.startswith("::error "))
        self.assertIn(f"databricks auth login --host {self.host}", annotation)

    def test_another_error_warns_and_continues(self):
        code, annotation = probe.outcome(
            403, '{"error_code": "PERMISSION_DENIED"}', self.host
        )
        self.assertEqual(code, 0)
        self.assertTrue(annotation.startswith("::warning::"))

    def test_an_error_page_becomes_one_short_line(self):
        # An annotation ends at its first newline, so the rest would spill
        # into the log as plain lines.
        page = "<html>\n<body>\n" + "Bad gateway " * 100 + "\n</body>\n</html>"
        code, annotation = probe.outcome(502, page, self.host)
        self.assertEqual(code, 0)
        self.assertNotIn("\n", annotation)
        self.assertLess(len(annotation), 400)

    def test_a_started_warehouse_continues(self):
        code, annotation = probe.outcome(200, "{}", self.host)
        self.assertEqual(code, 0)
        self.assertFalse(annotation.startswith("::"))


class WarehouseIdTest(unittest.TestCase):
    """The start call must name the warehouse, or a pause goes unreported."""

    def test_the_id_ends_the_path(self):
        for path in [
            "/sql/1.0/warehouses/abc123",
            "/sql/1.0/warehouses/abc123/",
            "/sql/1.0/warehouses/abc123?o=42",
        ]:
            with self.subTest(path=path):
                self.assertEqual(probe.warehouse_id(path), "abc123")


class RedirectTest(unittest.TestCase):
    """A redirect must not send the credentials to another URL."""

    def setUp(self):
        followed = self.followed = []

        class Fake(http.server.BaseHTTPRequestHandler):
            # Every request redirects to /elsewhere, which records a visit.
            def respond(self):
                if self.path == "/elsewhere":
                    followed.append(self.headers.get("Authorization"))
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"value": "x"}')
                    return
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.end_headers()

            do_GET = do_POST = respond

            def log_message(self, *args):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.addCleanup(self.server.shutdown)

    def test_the_warehouse_call_returns_a_redirect(self):
        status, _ = probe._post(
            f"{self.base}/start", b"", {"Authorization": "Bearer secret"}
        )
        self.assertEqual(status, 302)
        self.assertEqual(self.followed, [])

    def test_the_github_token_request_refuses_a_redirect(self):
        env = {
            "ACTIONS_ID_TOKEN_REQUEST_URL": f"{self.base}/token?api-version=2.0",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "secret",
        }
        with (
            mock.patch.dict(os.environ, env),
            self.assertRaises(urllib.error.HTTPError),
        ):
            probe._github_oidc_token("audience")
        self.assertEqual(self.followed, [])


class MainTest(unittest.TestCase):
    """The check's own failures must warn and let the tests run."""

    def test_a_reshaped_contract_warns_and_continues(self):
        with tempfile.TemporaryDirectory() as tmp:
            contract = pathlib.Path(tmp, "contract.json")
            contract.write_text('{"backends": {"databricks": {}}}')
            env = {
                "DATABRICKS_HOST": "https://example.cloud.databricks.com",
                "DATABRICKS_HTTP_PATH": "/sql/1.0/warehouses/abc",
            }
            out = io.StringIO()
            with (
                mock.patch.object(probe, "CONTRACT", contract),
                mock.patch.dict(os.environ, env),
                contextlib.redirect_stdout(out),
            ):
                code = probe.main()
        self.assertEqual(code, 0)
        self.assertTrue(out.getvalue().startswith("::warning::"))


if __name__ == "__main__":
    unittest.main()
