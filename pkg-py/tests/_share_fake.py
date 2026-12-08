"""A Posit Connect server held in memory, for the calls behind sharing.

``share_connect(monkeypatch)`` sets the environment a Connect app sees and
routes every HTTP client to the fake. ``fail`` maps ``"METHOD path"`` to a
status, or to ``"session"`` for an expired session token, so a test can make
one call fail.

Each API key acts as one user. The app's own key is Olive's, the owner's,
and each session token in ``sessions`` exchanges for a key of its own, so a
call made with the wrong key is seen as the wrong person.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest

from commons._connect_share import clear_share_cache
from tests._connect_fake import serve_connect

SERVER = "https://connect.example.com"


@dataclass
class ShareConnect:
    requests: list[str] = field(default_factory=list)
    # How long each request waits for an answer, by "METHOD path".
    read_timeouts: dict[str, float] = field(default_factory=dict)
    fail: dict[str, Any] = field(default_factory=dict)
    users: dict[str, dict[str, Any]] = field(
        default_factory=lambda: {
            "ada": {
                "guid": "ada",
                "username": "ada",
                "first_name": "Ada",
                "last_name": "Lovelace",
                "email": "ada@example.com",
                "user_role": "publisher",
            },
            "bob": {
                "guid": "bob",
                "username": "bob",
                "first_name": "Bob",
                "last_name": "",
                "email": "bob@example.com",
                "user_role": "viewer",
            },
            "olive": {
                "guid": "olive",
                "username": "olive",
                "first_name": "Olive",
                "last_name": "",
                "email": "olive@example.com",
                "user_role": "publisher",
            },
        }
    )
    groups: dict[str, dict[str, Any]] = field(default_factory=dict)
    members: dict[str, list[str]] = field(default_factory=dict)
    # The page of a group's members that Connect fails to answer.
    failing_member_pages: dict[str, int] = field(default_factory=dict)
    # The most members on a page, whatever size a request asks for.
    member_page_limit: int = 500
    content: dict[str, dict[str, Any]] = field(
        default_factory=lambda: {
            "app": {
                "guid": "app",
                "title": "Bird explorer",
                "content_url": f"{SERVER}/birds/",
                "access_type": "acl",
                "owner_guid": "olive",
            }
        }
    )
    permissions: dict[str, list[dict[str, Any]]] = field(
        default_factory=lambda: {
            "app": [{"id": "app-p1", "principal_guid": "bob", "principal_type": "user"}]
        }
    )
    integrations: list[dict[str, Any]] = field(
        default_factory=lambda: [
            {
                "guid": "publisher",
                "template": "connect",
                "auth_type": "Visitor API Key",
                "config": {"max_role": "Publisher"},
            }
        ]
    )
    associations: list[str] = field(default_factory=lambda: ["publisher"])
    # The user each session token belongs to.
    sessions: dict[str, str] = field(
        default_factory=lambda: {"session-token": "ada", "bob-session": "bob"}
    )
    # Principals a grant to fails for, so one grant of several can fail.
    refused: set[str] = field(default_factory=set)
    # Task polls that 404 before the task is known.
    unknown_polls: int = 0
    # Task polls that get no answer in time, after any that 404.
    unanswered_polls: int = 0
    task_code: int = 0
    bundles: list[bytes] = field(default_factory=list)
    counters: dict[str, int] = field(default_factory=dict)

    def next_id(self, prefix: str) -> str:
        self.counters[prefix] = self.counters.get(prefix, 0) + 1
        return f"{prefix}{self.counters[prefix]}"

    def viewers(self, guid: str) -> list[str]:
        return sorted(p["principal_guid"] for p in self.permissions.get(guid, []))

    def caller(self, request: httpx.Request) -> str:
        """The user whose API key made the request."""
        key = request.headers["authorization"].removeprefix("Key ")
        if key == "owner-key":
            return "olive"
        return key.removeprefix("visitor-key-")

    def can_see(self, request: httpx.Request, guid: str) -> bool:
        """Whether the caller owns ``guid`` or is on its list."""
        caller = self.caller(request)
        return caller == self.content[guid]["owner_guid"] or caller in self.viewers(
            guid
        )

    def respond(self, request: httpx.Request) -> httpx.Response:
        method = request.method
        path = request.url.path.removeprefix("/__api__/v1/")
        key = f"{method} {path}"
        self.requests.append(key)
        self.read_timeouts[key] = request.extensions["timeout"]["read"]
        fail = self.fail.get(key)
        if fail == "session":
            return httpx.Response(
                400, json={"code": 0, "error": "expired", "error_code": 215}
            )
        if fail is not None:
            return httpx.Response(fail, json={"error": "boom"})
        parts = path.split("/")
        body = _body(request)

        if path == "content/app/oauth/integrations/associations":
            if method == "PUT":
                self.associations = [x["oauth_integration_guid"] for x in body]
                return httpx.Response(204)
            return httpx.Response(
                200,
                json=[
                    {
                        "oauth_integration_guid": x["guid"],
                        "oauth_integration_template": x["template"],
                        "oauth_integration_auth_type": x["auth_type"],
                    }
                    for x in self.integrations
                    if x["guid"] in self.associations
                ],
            )
        if path == "oauth/integrations":
            return httpx.Response(200, json=self.integrations)
        if path == "oauth/integrations/credentials":
            form = dict(httpx.QueryParams(request.read().decode()))
            assert self.caller(request) == "olive", "only the app's key can exchange"
            user = self.sessions[form["subject_token"]]
            return httpx.Response(200, json={"access_token": f"visitor-key-{user}"})
        if parts[:2] == ["oauth", "integrations"] and len(parts) == 3:
            (found,) = [x for x in self.integrations if x["guid"] == parts[2]]
            return httpx.Response(200, json=found)
        if path == "user":
            return httpx.Response(200, json=self.users[self.caller(request)])
        if parts[0] == "users" and len(parts) == 2:
            if parts[1] not in self.users:
                return httpx.Response(404, json={"error": "not found"})
            return httpx.Response(200, json=self.users[parts[1]])
        if path == "users":
            prefix = request.url.params["prefix"].lower()
            found = [u for u in self.users.values() if u["username"].startswith(prefix)]
            size = int(request.url.params["page_size"])
            return httpx.Response(200, json={"results": found[:size]})
        if path == "groups":
            prefix = request.url.params["prefix"].lower()
            found = [
                g for g in self.groups.values() if g["name"].lower().startswith(prefix)
            ]
            size = int(request.url.params["page_size"])
            return httpx.Response(200, json={"results": found[:size]})
        if parts[0] == "groups" and len(parts) == 2:
            if parts[1] not in self.groups:
                return httpx.Response(404, json={"error": "not found"})
            return httpx.Response(200, json=self.groups[parts[1]])
        if parts[0] == "groups" and parts[2:] == ["members"]:
            guids = self.members.get(parts[1], [])
            page = int(request.url.params.get("page_number", 1))
            if page == self.failing_member_pages.get(parts[1]):
                return httpx.Response(500, json={"error": "boom"})
            # Connect puts 10 members on a page unless asked for more.
            size = int(request.url.params.get("page_size", 10))
            size = min(size, self.member_page_limit)
            start = (page - 1) * size
            members = [self.users[g] for g in guids[start : start + size]]
            return httpx.Response(200, json={"results": members, "total": len(guids)})
        if parts[0] == "tasks":
            if self.unknown_polls > 0:
                self.unknown_polls -= 1
                return httpx.Response(404, json={"error": "not found"})
            if self.unanswered_polls > 0:
                self.unanswered_polls -= 1
                raise httpx.ReadTimeout("no answer", request=request)
            return httpx.Response(200, json={"finished": True, "code": self.task_code})
        if path == "content" and method == "POST":
            guid = self.next_id("copy")
            self.content[guid] = {
                "guid": guid,
                "title": body["title"],
                "content_url": f"{SERVER}/content/{guid}/",
                "dashboard_url": f"{SERVER}/connect/#/apps/{guid}",
                "access_type": "acl",
                "owner_guid": self.caller(request),
            }
            self.permissions[guid] = []
            return httpx.Response(200, json=self.content[guid])
        if parts[0] != "content" or parts[1] not in self.content:
            return httpx.Response(404, json={"error": "not found"})

        guid = parts[1]
        if not self.can_see(request, guid):
            return httpx.Response(403, json={"error": "forbidden"})
        if len(parts) == 2:
            if method == "DELETE":
                del self.content[guid]
                return httpx.Response(204)
            if method == "PATCH":
                self.content[guid]["access_type"] = body["access_type"]
            return httpx.Response(200, json=self.content[guid])
        if parts[2] == "bundles":
            self.bundles.append(request.read())
            return httpx.Response(200, json={"id": self.next_id("bundle")})
        if parts[2] == "deploy":
            return httpx.Response(200, json={"task_id": self.next_id("task")})
        if parts[2] == "permissions":
            if method == "POST" and body["principal_guid"] in self.refused:
                return httpx.Response(500, json={"error": "boom"})
            if method == "POST":
                permission = {
                    "id": self.next_id("p"),
                    "principal_guid": body["principal_guid"],
                    "principal_type": body["principal_type"],
                    "role": body["role"],
                }
                self.permissions[guid].append(permission)
                return httpx.Response(200, json=permission)
            if method == "DELETE":
                self.permissions[guid] = [
                    p for p in self.permissions[guid] if p["id"] != parts[3]
                ]
                return httpx.Response(204)
            return httpx.Response(200, json=self.permissions[guid])
        raise AssertionError(f"unexpected request to {key}")


def _body(request: httpx.Request) -> Any:
    raw = request.read()
    if request.headers.get("content-type", "").startswith("application/json"):
        return json.loads(raw)
    return None


def share_connect(monkeypatch: pytest.MonkeyPatch) -> ShareConnect:
    """Run this test as a Connect app, against a fresh fake server."""
    monkeypatch.setenv("POSIT_PRODUCT", "CONNECT")
    monkeypatch.setenv("CONNECT_CONTENT_GUID", "app")
    monkeypatch.setenv("CONNECT_SERVER", SERVER)
    monkeypatch.setenv("CONNECT_API_KEY", "owner-key")
    clear_share_cache()
    connect = ShareConnect()
    serve_connect(monkeypatch, connect.respond)
    monkeypatch.setattr("commons._connect_share.time.sleep", lambda seconds: None)
    return connect
