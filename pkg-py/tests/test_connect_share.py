"""The Connect calls behind sharing, against a Connect fake.

A viewer publishes a copy as themselves, so these calls decide who owns the
copy, whether an old copy is reused or replaced, and what the viewer is told
when Connect refuses. A wrong answer orphans links people already have, or
publishes as the wrong account.
"""

from __future__ import annotations

import io
import tarfile

import pytest

from commons._connect_share import (
    ShareError,
    app_access,
    app_info,
    app_people,
    search_principals,
    share_audience,
    share_deploy,
    share_open,
    visitor_role,
)
from tests._share_fake import share_connect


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
    assert opened.visitor.api_key == "visitor-key"
    assert connect.content[opened.content["guid"]]["owner_guid"] == "ada"


def test_sharing_again_reuses_the_copy_or_replaces_one_that_is_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = share_connect(monkeypatch)
    first = share_open("session-token", "publisher", "Orders").content["guid"]

    again = share_open("session-token", "publisher", "Orders", guid=first)
    assert not again.created
    assert again.content["guid"] == first

    del connect.content[first]
    replaced = share_open("session-token", "publisher", "Orders", guid=first)
    assert replaced.created
    assert replaced.content["guid"] != first


def test_a_copy_someone_else_owns_is_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = share_connect(monkeypatch)
    first = share_open("session-token", "publisher", "Orders").content["guid"]
    connect.content[first]["owner_guid"] = "olive"

    assert share_open("session-token", "publisher", "Orders", guid=first).created


def test_a_copy_that_cannot_be_read_for_now_is_not_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = share_connect(monkeypatch)
    first = share_open("session-token", "publisher", "Orders").content["guid"]
    connect.fail[f"GET content/{first}"] = 503

    # Replacing it would orphan the links people have to it.
    with pytest.raises(Exception, match="503"):
        share_open("session-token", "publisher", "Orders", guid=first)
    assert len(connect.content) == 2


def test_a_viewer_account_is_told_it_cannot_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = share_connect(monkeypatch)
    connect.users["ada"]["user_role"] = "viewer"

    assert visitor_role("session-token", "publisher") == "viewer"
    with pytest.raises(ShareError, match="Publisher account"):
        share_open("session-token", "publisher", "Orders")


def test_an_expired_connect_session_tells_the_viewer_to_reload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = share_connect(monkeypatch)
    connect.fail["POST oauth/integrations/credentials"] = "session"

    with pytest.raises(ShareError, match="Reload the page"):
        share_open("session-token", "publisher", "Orders")


def test_a_deploy_is_awaited_past_the_moment_its_task_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = share_connect(monkeypatch)
    opened = share_open("session-token", "publisher", "Orders")
    connect.unknown_polls = 2

    share_deploy(opened.visitor, opened.content["guid"], archive())

    assert connect.bundles == [archive()]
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


def test_an_apps_audience_is_its_owner_its_people_and_its_groups_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = share_connect(monkeypatch)
    connect.groups = {"g1": {"guid": "g1", "name": "Bird team"}}
    connect.members = {"g1": ["ada", "bob"]}
    connect.permissions["app"].append(
        {"id": "app-p2", "principal_guid": "g1", "principal_type": "group"}
    )
    opened = share_open("session-token", "publisher", "Orders")

    access = app_access(opened.visitor)
    people = app_people(opened.visitor, access)

    assert access["access_type"] == "acl"
    assert people is not None
    assert [p["guid"] for p in people] == ["bob", "g1", "ada", "olive"]


def test_an_app_open_to_everyone_offers_anyone(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = share_connect(monkeypatch)
    connect.content["app"]["access_type"] = "logged_in"
    opened = share_open("session-token", "publisher", "Orders")

    assert app_people(opened.visitor, app_access(opened.visitor)) is None


def test_the_app_names_itself_on_shared_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    share_connect(monkeypatch)

    assert app_info() == {
        "url": "https://connect.example.com/birds/",
        "title": "Bird explorer",
    }
