"""The Posit Connect calls behind sharing a copy.

A viewer publishes a copy as themselves: the app exchanges their session
token for a key through a Visitor API Key integration, and every call that
makes or changes the copy uses that key. Each call blocks, so a server runs
them off its event loop.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from ._connect import (
    ConnectClient,
    ConnectError,
    connect_content_guid,
    content,
)

__all__ = [
    "ShareError",
    "ShareOpened",
    "app_access",
    "app_info",
    "app_people",
    "delete_content",
    "grant",
    "permissions",
    "principal",
    "revoke",
    "search_principals",
    "set_access",
    "share_audience",
    "share_deploy",
    "share_error_message",
    "share_open",
    "visitor_role",
]

logger = logging.getLogger(__name__)

SHARE_ERROR_MESSAGES = {
    "role": (
        "Your Connect account can't publish content. Ask your Connect "
        "administrator for a Publisher account."
    ),
    "session": "Your Connect session has expired. Reload the page and try again.",
    "deploy": "Posit Connect couldn't deploy the copy. Try again.",
    "timeout": "Posit Connect took too long to deploy the copy. Try again.",
}

# Connect reports an expired or foreign session token as this error code.
_SESSION_ERROR_CODE = 215

# Results a people search shows.
SEARCH_LIMIT = 8

# Seconds to wait for each answer to a viewer's request. Connect answers an
# upload only once it has unpacked the bundle.
_VISITOR_TIMEOUT = 60

# The most members Connect puts on a page.
_MEMBER_PAGE_SIZE = 500

# People and groups looked up at once.
_PEOPLE_WORKERS = 10


class ShareError(RuntimeError):
    """A share failed for a reason the viewer can act on."""

    def __init__(self, reason: str) -> None:
        super().__init__(SHARE_ERROR_MESSAGES[reason])
        self.reason = reason


def share_error_message(err: BaseException) -> str:
    """What a viewer reads when a share fails: the reason, when it is one."""
    if isinstance(err, ShareError):
        return str(err)
    return "Couldn't share to Posit Connect. Try again."


@dataclass
class ShareOpened:
    """A share as the viewer: their key, who they are, and the copy's content.

    ``created`` says the content is new, because the viewer had no copy or
    the one they had is gone. ``visitor`` stays open for the share's later
    calls, so the caller closes it when the share ends.
    """

    visitor: ConnectClient
    user: dict[str, Any]
    content: dict[str, Any]
    created: bool


# What this process learned about its own content. Failures are not kept,
# so a later session checks again.
_cache: dict[str, Any] = {}
_cache_lock = threading.Lock()


def clear_share_cache() -> None:
    with _cache_lock:
        _cache.clear()


def share_audience(before_attach: Callable[[], None] = lambda: None) -> str | None:
    """The guid of the integration that gives viewers a key that can publish.

    None when there is none, and sharing is off.
    """
    with _cache_lock:
        if "audience" in _cache:
            return _cache["audience"]
    try:
        with ConnectClient.from_env() as owner:
            audience = _visitor_integration(
                owner, connect_content_guid(), before_attach
            )
    except (ConnectError, ValueError, KeyError, TypeError):
        logger.warning(
            "Couldn't set up this content's integrations, so sharing is off.",
            exc_info=True,
        )
        return None
    with _cache_lock:
        _cache["audience"] = audience
    return audience


def _visitor_integration(
    client: ConnectClient, guid: str, before_attach: Callable[[], None]
) -> str | None:
    """An associated integration that can publish, associating one if needed.

    An integration capped at the Viewer role can't publish. Connect ships a
    suitable integration, but each content item must be associated with it.
    """
    if not guid:
        return None
    associations = client.request(
        "GET", "content", guid, "oauth", "integrations", "associations"
    ).json()
    for association in associations:
        if (
            association.get("oauth_integration_template") != "connect"
            or association.get("oauth_integration_auth_type") != "Visitor API Key"
        ):
            continue
        integration_guid = association["oauth_integration_guid"]
        integration = client.request(
            "GET", "oauth", "integrations", integration_guid
        ).json()
        if (integration.get("config") or {}).get("max_role") != "Viewer":
            return integration_guid
    attached = _attach_visitor_integration(client, guid, associations, before_attach)
    if attached is None:
        logger.warning(
            "Posit Connect has no Visitor API Key integration that can publish, "
            "so sharing is off."
        )
    return attached


def _attach_visitor_integration(
    client: ConnectClient,
    guid: str,
    associations: list[dict[str, Any]],
    before_attach: Callable[[], None],
) -> str | None:
    """Associate the least privileged integration that can publish.

    Associating replaces the content's associations, so the existing ones are
    sent along with it. Connect then restarts the content, so
    ``before_attach`` can prepare the session that causes it.
    """
    integrations = client.request("GET", "oauth", "integrations").json()
    candidates = [
        integration
        for integration in integrations
        if integration.get("template") == "connect"
        and integration.get("auth_type") == "Visitor API Key"
        and (integration.get("config") or {}).get("max_role") not in (None, "Viewer")
    ]
    if not candidates:
        return None
    publishers = [c for c in candidates if c["config"]["max_role"] == "Publisher"]
    chosen = (publishers or candidates)[0]
    guids = [a["oauth_integration_guid"] for a in associations] + [chosen["guid"]]
    before_attach()
    client.request(
        "PUT",
        "content",
        guid,
        "oauth",
        "integrations",
        "associations",
        json=[{"oauth_integration_guid": g} for g in guids],
    )
    return chosen["guid"]


def _visitor(token: str, audience: str) -> ConnectClient:
    """A client that acts as the viewer whose session ``token`` is."""
    with ConnectClient.from_env(timeout=_VISITOR_TIMEOUT) as owner:
        try:
            body = owner.request(
                "POST",
                "oauth",
                "integrations",
                "credentials",
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
                    "subject_token_type": "urn:posit:connect:user-session-token",
                    "subject_token": token,
                    "requested_token_type": "urn:posit:connect:api-key",
                    "audience": audience,
                },
            ).json()
        except ConnectError as error:
            if _error_code(error) == _SESSION_ERROR_CODE:
                raise ShareError("session") from error
            raise
        return ConnectClient(
            owner.server, body["access_token"], timeout=_VISITOR_TIMEOUT
        )


def _error_code(error: ConnectError) -> object:
    try:
        return error.response.json().get("error_code") if error.response else None
    except ValueError:
        return None


def visitor_role(token: str, audience: str) -> str | None:
    """The viewer's Connect role, such as ``viewer`` or ``publisher``."""
    with _visitor(token, audience) as visitor:
        return visitor.request("GET", "user").json().get("user_role")


def share_open(
    token: str, audience: str, title: str, guid: str | None = None
) -> ShareOpened:
    """Open a share as the viewer, making the copy's content if they have none.

    ``guid`` is the copy the conversation made before. It is reused while the
    viewer still owns it. Making the content before the deploy gives the
    viewer a link right away.
    """
    visitor = _visitor(token, audience)
    try:
        user = visitor.request("GET", "user").json()
        if user.get("user_role") == "viewer":
            raise ShareError("role")
        item = _owned_content(visitor, guid, user["guid"]) if guid else None
        created = item is None
        if item is None:
            item = visitor.request("POST", "content", json={"title": title}).json()
    except BaseException:
        visitor.close()
        raise
    return ShareOpened(visitor=visitor, user=user, content=item, created=created)


def _owned_content(
    client: ConnectClient, guid: str, user_guid: str
) -> dict[str, Any] | None:
    """The copy ``guid`` when the viewer still owns it.

    Only a copy that is gone or out of reach is replaced. Any other failure
    raises, since replacing the copy would orphan the links people have.
    """
    response = client.request("GET", "content", guid, accept=(403, 404))
    if response.status_code in (403, 404):
        return None
    item = response.json()
    return item if item.get("owner_guid") == user_guid else None


def share_deploy(
    visitor: ConnectClient, guid: str, archive: bytes, timeout: float = 300
) -> None:
    """Upload ``archive`` as the copy's bundle, deploy it, and wait for it."""
    bundle = visitor.request(
        "POST",
        "content",
        guid,
        "bundles",
        content=archive,
        content_type="application/gzip",
    ).json()
    task = visitor.request(
        "POST", "content", guid, "deploy", json={"bundle_id": bundle["id"]}
    ).json()
    _wait_task(visitor, task["task_id"], timeout)


def _wait_task(client: ConnectClient, id: str, timeout: float) -> None:
    """Wait for task ``id`` to finish.

    It can 404 briefly before it exists. A poll that gets no answer is tried
    again, since the deploy goes on without it.
    """
    deadline = time.monotonic() + timeout
    while True:
        # Near the limit, a poll waits less, so a slow answer can't add a minute.
        left = max(deadline - time.monotonic(), 1)
        try:
            response = client.request(
                "GET",
                "tasks",
                id,
                accept=(404,),
                timeout=min(left, _VISITOR_TIMEOUT),
            )
        except ConnectError as error:
            if error.status_code is not None:
                raise
            response = None
        if response is not None and response.status_code == 200:
            task = response.json()
            if task.get("finished"):
                if task.get("code") != 0:
                    raise ShareError("deploy")
                return
        if time.monotonic() > deadline:
            raise ShareError("timeout")
        time.sleep(1)


def user_principal(user: dict[str, Any]) -> dict[str, Any]:
    name = f"{user.get('first_name') or ''} {user.get('last_name') or ''}".strip()
    return {
        "guid": user["guid"],
        "type": "user",
        "name": name or user.get("username"),
        "detail": user.get("email") or user.get("username"),
    }


def group_principal(group: dict[str, Any]) -> dict[str, Any]:
    return {
        "guid": group["guid"],
        "type": "group",
        "name": group["name"],
        "detail": "Group",
    }


def search_principals(
    client: ConnectClient, query: str, limit: int = SEARCH_LIMIT
) -> list[dict[str, Any]]:
    """Users and groups whose name starts with ``query``, as one list."""
    params = {"prefix": query, "page_size": limit}
    users = client.request("GET", "users", params=params).json()
    groups = client.request("GET", "groups", params=params).json()
    return [user_principal(u) for u in users.get("results") or []] + [
        group_principal(g) for g in groups.get("results") or []
    ]


def principal(client: ConnectClient, kind: str, guid: str) -> dict[str, Any]:
    if kind == "group":
        return group_principal(client.request("GET", "groups", guid).json())
    return user_principal(client.request("GET", "users", guid).json())


def permissions(client: ConnectClient, guid: str) -> list[dict[str, Any]]:
    return client.request("GET", "content", guid, "permissions").json()


def grant(
    client: ConnectClient, guid: str, principal_guid: str, kind: str
) -> dict[str, Any]:
    """Let one person or group view the copy. Returns the permission."""
    return client.request(
        "POST",
        "content",
        guid,
        "permissions",
        json={
            "principal_guid": principal_guid,
            "principal_type": kind,
            "role": "viewer",
        },
    ).json()


def revoke(client: ConnectClient, guid: str, permission_id: str) -> None:
    client.request("DELETE", "content", guid, "permissions", str(permission_id))


def set_access(client: ConnectClient, guid: str, access_type: str) -> None:
    client.request("PATCH", "content", guid, json={"access_type": access_type})


def delete_content(client: ConnectClient, guid: str) -> None:
    client.request("DELETE", "content", guid)


def app_access(visitor: ConnectClient) -> dict[str, Any]:
    """Who can open this app: its access type and, for a list, its people.

    Reading the list takes the app's own key, since the viewer's may not be
    allowed to; the viewer's key is the fallback.
    """
    guid = connect_content_guid()

    def read(client: ConnectClient) -> dict[str, Any]:
        app = content(client, guid)
        access = {
            "access_type": app.get("access_type"),
            "owner_guid": app.get("owner_guid"),
            "principals": [],
        }
        if app.get("access_type") == "acl":
            access["principals"] = permissions(client, guid)
        return access

    try:
        owner = ConnectClient.from_env()
    except ValueError:
        return read(visitor)
    with owner:
        try:
            return read(owner)
        except ConnectError:
            return read(visitor)


def app_people(
    client: ConnectClient, access: dict[str, Any]
) -> list[dict[str, Any]] | None:
    """Everyone who can open the app, as people and groups the dialog can offer.

    The app's owner, the people and groups it lists, and those groups'
    members. None when the app is open to everyone on the server.
    """
    if access.get("access_type") != "acl":
        return None
    listed = [
        (item.get("principal_type"), item["principal_guid"])
        for item in access.get("principals") or []
    ]
    if access.get("owner_guid"):
        listed.append(("user", access["owner_guid"]))

    def look_up(entry: tuple[str | None, str]) -> list[dict[str, Any]]:
        kind, guid = entry
        # One unreadable person shouldn't hide the rest.
        try:
            if kind == "group":
                return _group_people(client, guid)
            return [principal(client, "user", guid)]
        except ConnectError:
            return []

    with ThreadPoolExecutor(max_workers=_PEOPLE_WORKERS) as pool:
        found = list(pool.map(look_up, listed))
    unique: dict[str, dict[str, Any]] = {}
    for people in found:
        for person in people:
            unique.setdefault(person["guid"], person)
    return list(unique.values())


def _group_people(client: ConnectClient, guid: str) -> list[dict[str, Any]]:
    group = principal(client, "group", guid)
    return [group, *(user_principal(u) for u in _group_members(client, guid))]


def _group_members(client: ConnectClient, guid: str) -> list[dict[str, Any]]:
    """The group's members, up to the first page that can't be read."""
    members: list[dict[str, Any]] = []
    page_number = 1
    while True:
        params = {"page_size": _MEMBER_PAGE_SIZE, "page_number": page_number}
        try:
            body = client.request(
                "GET", "groups", guid, "members", params=params
            ).json()
        except ConnectError:
            return members
        page = body.get("results") or []
        members.extend(page)
        # Connect's total counts the members on every page.
        if not page or len(members) >= (body.get("total") or 0):
            return members
        page_number += 1


def app_info() -> dict[str, Any]:
    """The app's link and title, for shared pages and untitled outputs."""
    with _cache_lock:
        if "app_info" in _cache:
            return _cache["app_info"]
    try:
        with ConnectClient.from_env() as owner:
            app = content(owner, connect_content_guid())
    except (ConnectError, ValueError):
        return {}
    info = {"url": app.get("content_url"), "title": app.get("title") or app.get("name")}
    with _cache_lock:
        _cache["app_info"] = info
    return info
