"""Tests for databricks-workspace-active.py.

The check must stop a job only for a paused workspace, which Databricks
reports with `denyReason: INACTIVE`. Any other error must reach the tests,
because the tests report it more precisely.

Run: python3 test_databricks_workspace_active.py
"""

import importlib.util
import json
import pathlib
import unittest

spec = importlib.util.spec_from_file_location(
    "databricks_workspace_active",
    pathlib.Path(__file__).parent / "databricks-workspace-active.py",
)
assert spec and spec.loader
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)

is_paused = probe.is_paused


def gatekeeper(deny_reason: str) -> str:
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
                    "domain": "resource-gatekeeper",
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

    def test_a_started_warehouse_continues(self):
        code, annotation = probe.outcome(200, "{}", self.host)
        self.assertEqual(code, 0)
        self.assertFalse(annotation.startswith("::"))


if __name__ == "__main__":
    unittest.main()
