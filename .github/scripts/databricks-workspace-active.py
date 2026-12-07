"""Stop a live Databricks job early when the workspace is paused.

A Databricks Free Edition workspace pauses when its owner has not signed in for
a few days, and then refuses every query. Without this check, each live test
fails on its own with the same unclear error.

Asks the test warehouse to start, as the job's service principal. A paused
workspace refuses with `denyReason: INACTIVE`, and the job fails with one
message that says how to resume it. Any other failure is left for the tests
to report.

    python3 .github/scripts/databricks-workspace-active.py
"""

import base64
import json
import os
import pathlib
import sys
import urllib.error
import urllib.parse
import urllib.request

CONTRACT = pathlib.Path(__file__).parent / "../../tests/shared/live-warehouse-env.json"

PAUSED_MESSAGE = (
    "The Databricks workspace is paused because its owner has not signed in "
    "for several days. The owner must run `databricks auth login --host {host}` "
    "and finish the sign-in in a browser. Then re-run this job. "
    "See https://github.com/posit-dev/commons/issues/535."
)


def is_paused(status: int, body: str) -> bool:
    """Whether a response says the workspace is paused for inactivity."""
    if status != 400:
        return False
    try:
        parsed = json.loads(body)
    except ValueError:
        return False
    details = parsed.get("details") if isinstance(parsed, dict) else None
    if not isinstance(details, list):
        return False
    for detail in details:
        if not isinstance(detail, dict):
            continue
        metadata = detail.get("metadata")
        if (
            detail.get("domain") == "resource-gatekeeper"
            and isinstance(metadata, dict)
            and metadata.get("denyReason") == "INACTIVE"
        ):
            return True
    return False


def outcome(status: int, body: str, host: str) -> tuple[int, str]:
    """The exit code and workflow annotation for a warehouse start response."""
    if is_paused(status, body):
        message = PAUSED_MESSAGE.format(host=host)
        return 1, f"::error title=Databricks workspace paused::{message}"
    if status != 200:
        # An annotation ends at the first newline, and an error page can be long.
        summary = " ".join(body.split())[:300]
        return 0, f"::warning::Starting the warehouse returned HTTP {status}: {summary}"
    return 0, "The Databricks workspace is active."


def warehouse_id(http_path: str) -> str:
    """The warehouse ID at the end of a SQL warehouse's HTTP path."""
    return urllib.parse.urlsplit(http_path).path.rstrip("/").rsplit("/", 1)[-1]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # urllib copies the Authorization header to a redirect's target, even on
    # another host. Refused, a redirect is returned as an HTTPError instead.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _post(url: str, data: bytes, headers: dict[str, str]) -> tuple[int, str]:
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with _opener.open(request, timeout=30) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


def _github_oidc_token(audience: str) -> str:
    url = (
        os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"]
        + "&"
        + urllib.parse.urlencode({"audience": audience})
    )
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": "bearer " + os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]
        },
    )
    with _opener.open(request, timeout=30) as response:
        return json.load(response)["value"]


def _access_token(host: str, scope: str) -> str:
    """A token for the service principal, from its secret or GitHub OIDC."""
    token_url = f"{host}/oidc/v1/token"
    form = {"scope": scope}
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    secret = os.environ.get("DATABRICKS_CLIENT_SECRET")
    client_id = os.environ["DATABRICKS_CLIENT_ID"]
    if secret:
        form["grant_type"] = "client_credentials"
        basic = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
        headers["Authorization"] = f"Basic {basic}"
    else:
        audience = os.environ.get("DATABRICKS_TOKEN_AUDIENCE") or token_url
        form |= {
            "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
            "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
            "subject_token": _github_oidc_token(audience),
            "client_id": client_id,
        }
    status, body = _post(token_url, urllib.parse.urlencode(form).encode(), headers)
    if status != 200:
        raise RuntimeError(f"the token request returned HTTP {status}")
    return json.loads(body)["access_token"]


def main() -> int:
    host = "https://" + os.environ["DATABRICKS_HOST"].removeprefix("https://").rstrip(
        "/"
    )
    try:
        warehouse = warehouse_id(os.environ["DATABRICKS_HTTP_PATH"])
        contract = json.loads(CONTRACT.read_text())
        scope = contract["backends"]["databricks"]["connection"]["scopes"]
        token = _access_token(host, scope)
        status, body = _post(
            f"{host}/api/2.0/sql/warehouses/{warehouse}/start",
            b"",
            {"Authorization": f"Bearer {token}"},
        )
    except Exception as error:  # noqa: BLE001
        print(f"::warning::Could not check the Databricks workspace: {error}")
        return 0
    code, annotation = outcome(status, body, host)
    print(annotation)
    return code


if __name__ == "__main__":
    sys.exit(main())
