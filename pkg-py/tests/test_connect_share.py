"""The Connect calls behind sharing, against a Connect fake.

A viewer publishes a copy as themselves, so these calls decide who owns the
copy, who can open it, and what the app's audience is. A wrong answer
publishes as the wrong account or shows the copy to the wrong people. When an
old copy is reused is a shared contract, run by ``test_share_shared.py``.
"""

from __future__ import annotations

import io
import tarfile
import threading

import httpx
import pytest

from commons._connect import ConnectClient, ConnectError
from commons._connect_share import (
    ShareError,
    app_access,
    app_info,
    app_people,
    grant,
    permissions,
    revoke,
    search_principals,
    set_access,
    share_audience,
    share_deploy,
    share_open,
    visitor_role,
)
from tests._share_fake import SERVER, ShareConnect, share_connect


def archive() -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        info = tarfile.TarInfo("index.html")
        tar.addfile(info, io.BytesIO(b""))
    return buffer.getvalue()


def test_sharing_uses_a_visitor_key_integration_that_can_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = share_connect(monkeypatch)

    assert share_audience() == "publisher"
    # The answer is kept, so a later session asks nothing.
    connect.requests.clear()
    assert share_audience() == "publisher"
    assert connect.requests == []


def test_an_app_without_one_is_given_the_least_privileged_that_can_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = share_connect(monkeypatch)
    connect.integrations = [
        {
            "guid": "viewer",
            "template": "connect",
            "auth_type": "Visitor API Key",
            "config": {"max_role": "Viewer"},
        },
        {
            "guid": "admin",
            "template": "connect",
            "auth_type": "Visitor API Key",
            "config": {"max_role": "Administrator"},
        },
        {
            "guid": "publisher",
            "template": "connect",
            "auth_type": "Visitor API Key",
            "config": {"max_role": "Publisher"},
        },
    ]
    connect.associations = ["viewer"]
    attached: list[bool] = []

    assert share_audience(lambda: attached.append(True)) == "publisher"

    # The existing association is kept, and the session is warned first.
    assert connect.associations == ["viewer", "publisher"]
    assert attached == [True]


def test_an_app_that_cannot_get_one_does_not_share_and_checks_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = share_connect(monkeypatch)
    connect.fail["GET content/app/oauth/integrations/associations"] = 500

    assert share_audience() is None
    del connect.fail["GET content/app/oauth/integrations/associations"]
    assert share_audience() == "publisher"


def test_a_first_share_makes_content_the_viewer_owns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = share_connect(monkeypatch)

    opened = share_open("session-token", "publisher", "Orders by region")

    assert opened.created
    assert opened.user["guid"] == "ada"
    assert opened.content["title"] == "Orders by region"
    assert opened.visitor.api_key == "visitor-key-ada"
    assert connect.content[opened.content["guid"]]["owner_guid"] == "ada"


def test_each_viewer_shares_under_their_own_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = share_connect(monkeypatch)
    connect.users["bob"]["user_role"] = "publisher"
    first = share_open("session-token", "publisher", "Orders").content["guid"]

    bobs = share_open("bob-session", "publisher", "Orders", guid=first)

    assert bobs.created
    assert bobs.user["guid"] == "bob"
    assert connect.content[bobs.content["guid"]]["owner_guid"] == "bob"
    assert connect.content[first]["owner_guid"] == "ada"


def test_the_role_check_reads_the_viewer_not_the_app_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    share_connect(monkeypatch)

    assert visitor_role("session-token", "publisher") == "publisher"
    assert visitor_role("bob-session", "publisher") == "viewer"


def test_a_deploy_is_awaited_past_the_moment_its_task_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = share_connect(monkeypatch)
    opened = share_open("session-token", "publisher", "Orders")
    connect.unknown_polls = 2

    bundle = archive()

    share_deploy(opened.visitor, opened.content["guid"], bundle)

    assert connect.bundles == [bundle]
    assert [r for r in connect.requests if r.startswith("GET tasks/")] == [
        "GET tasks/task1"
    ] * 3


def test_a_failed_deploy_reports_why_in_words_a_viewer_can_act_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = share_connect(monkeypatch)
    opened = share_open("session-token", "publisher", "Orders")
    connect.task_code = 1

    with pytest.raises(ShareError, match="couldn't deploy the copy"):
        share_deploy(opened.visitor, opened.content["guid"], archive())


def test_a_deploy_that_never_finishes_gives_up_at_the_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deploy whose task never appears must end the share, not hang it."""
    connect = share_connect(monkeypatch)
    opened = share_open("session-token", "publisher", "Orders")
    connect.unknown_polls = 1_000_000

    with pytest.raises(ShareError) as timed_out:
        share_deploy(opened.visitor, opened.content["guid"], archive(), timeout=0)

    assert timed_out.value.reason == "timeout"


def test_a_deploy_outlasts_polls_connect_does_not_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deploy goes on in Connect, so one slow answer isn't a failed share."""
    connect = share_connect(monkeypatch)
    opened = share_open("session-token", "publisher", "Orders")
    connect.unanswered_polls = 2

    share_deploy(opened.visitor, opened.content["guid"], archive())

    assert connect.requests.count("GET tasks/task1") == 3


def test_a_deploy_connect_refuses_to_report_on_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = share_connect(monkeypatch)
    opened = share_open("session-token", "publisher", "Orders")
    connect.fail["GET tasks/task1"] = 500

    with pytest.raises(ConnectError):
        share_deploy(opened.visitor, opened.content["guid"], archive())


def test_a_share_waits_for_a_slow_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    """Connect unpacks a whole bundle before it answers the upload.

    Giving up on the new content's request could also leave a copy behind that
    the viewer never hears about.
    """
    connect = share_connect(monkeypatch)
    opened = share_open("session-token", "publisher", "Orders")
    guid = opened.content["guid"]
    share_deploy(opened.visitor, guid, archive())

    for request in (
        "POST oauth/integrations/credentials",
        "POST content",
        f"POST content/{guid}/bundles",
        f"POST content/{guid}/deploy",
    ):
        assert connect.read_timeouts[request] >= 60


def test_only_an_expired_session_is_reported_as_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Any other failed token exchange is a Connect error, not a stale session.

    Telling the viewer to sign in again would not help when Connect itself
    failed.
    """
    connect = share_connect(monkeypatch)
    connect.fail["POST oauth/integrations/credentials"] = 500

    with pytest.raises(ConnectError):
        share_open("session-token", "publisher", "Orders")


def test_a_share_that_fails_to_open_closes_the_viewers_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each failed share would otherwise leave an HTTP client open."""
    connect = share_connect(monkeypatch)
    connect.fail["POST content"] = 500
    closed: list[str] = []
    close = ConnectClient.close

    def record(client: ConnectClient) -> None:
        closed.append(client.api_key)
        close(client)

    monkeypatch.setattr(ConnectClient, "close", record)

    with pytest.raises(ConnectError):
        share_open("session-token", "publisher", "Orders")

    assert "visitor-key-ada" in closed


def test_people_search_lists_users_and_groups_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = share_connect(monkeypatch)
    connect.groups = {"g1": {"guid": "g1", "name": "Bird team"}}
    opened = share_open("session-token", "publisher", "Orders")

    assert search_principals(opened.visitor, "b") == [
        {"guid": "bob", "type": "user", "name": "Bob", "detail": "bob@example.com"},
        {"guid": "g1", "type": "group", "name": "Bird team", "detail": "Group"},
    ]


def test_the_app_names_itself_on_shared_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    share_connect(monkeypatch)

    assert app_info() == {
        "url": "https://connect.example.com/birds/",
        "title": "Bird explorer",
    }


def test_access_changes_reach_the_copy_as_viewer_grants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = share_connect(monkeypatch)
    connect.groups = {"g1": {"guid": "g1", "name": "Bird team"}}
    opened = share_open("session-token", "publisher", "Orders")
    guid = opened.content["guid"]

    bob = grant(opened.visitor, guid, "bob", "user")
    grant(opened.visitor, guid, "g1", "group")
    set_access(opened.visitor, guid, "logged_in")

    assert [
        (p["principal_guid"], p["principal_type"], p["role"])
        for p in permissions(opened.visitor, guid)
    ] == [
        ("bob", "user", "viewer"),
        ("g1", "group", "viewer"),
    ]
    assert connect.content[guid]["access_type"] == "logged_in"

    revoke(opened.visitor, guid, bob["id"])
    assert connect.viewers(guid) == ["g1"]


def test_an_apps_access_is_read_with_its_own_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = share_connect(monkeypatch)
    connect.permissions["app"].append(
        {"id": "app-p2", "principal_guid": "g1", "principal_type": "group"}
    )
    opened = share_open("session-token", "publisher", "Orders")

    access = app_access(opened.visitor)

    # Ada is not on the app's list, so only the app's key can read it.
    assert access["access_type"] == "acl"
    assert access["owner_guid"] == "olive"
    assert [p["principal_guid"] for p in access["principals"]] == ["bob", "g1"]


def test_the_apps_people_are_looked_up_together() -> None:
    """The people search waits for these lookups, one or two for each entry.

    Each lookup here waits for another to be under way, so lookups made one at
    a time would fail.
    """
    connect = ShareConnect()
    together = threading.Barrier(3, timeout=10)

    def wait_then_respond(request: httpx.Request) -> httpx.Response:
        together.wait()
        return connect.respond(request)

    http = httpx.Client(transport=httpx.MockTransport(wait_then_respond))
    access = {
        "access_type": "acl",
        "owner_guid": "olive",
        "principals": [
            {"principal_guid": "ada", "principal_type": "user"},
            {"principal_guid": "bob", "principal_type": "user"},
        ],
    }

    people = app_people(ConnectClient(SERVER, "owner-key", http=http), access)

    assert people is not None
    assert [p["guid"] for p in people] == ["ada", "bob", "olive"]
