"""Sharing a document, plot, or table from the chat to Posit Connect.

Each test drives a real shiny session against the Connect fake, the way a
viewer's browser would. A copy that is replaced when it should be reused
orphans the links people already have, and one granted to the wrong people
leaks what it shows, so the tests check what Connect ends up holding as well
as what the dialog says.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from collections.abc import Callable
from typing import Any

import pytest

pytest.importorskip("shinychat", reason="commons[shiny] is not installed")

from shiny import reactive

from commons._connect import ConnectClient
from commons._connect_share import SHARE_ERROR_MESSAGES
from commons._ui._share import (
    SHINYCHAT_TOOLBAR_SELECTOR,
    ShareReceipts,
    ShareTarget,
    share_access_note,
    share_copy_button,
    share_filter_people,
    share_people_ui,
    share_results_ui,
    share_server,
    share_status_ui,
)
from tests._session import IdleSession
from tests._share_fake import ShareConnect, share_connect
from tests._share_session import FakeHistory, ShareChat, ShareSession, share_chat


async def open_session(
    monkeypatch: pytest.MonkeyPatch,
    token: str = "session-token",
    app_access: str = "acl",
) -> tuple[ShareConnect, ShareChat, ShareSession]:
    connect = share_connect(monkeypatch)
    connect.content["app"]["access_type"] = app_access
    s = share_chat()
    session = ShareSession(s.server, token=token)
    await session.start()
    return connect, s, session


async def open_output_share(
    session: ShareSession, s: ShareChat, nonce: int = 1
) -> None:
    await session.set_inputs(chat_share_output={"id": s.output_id, "nonce": nonce})


def test_sharing_is_off_outside_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("POSIT_PRODUCT", raising=False)
    monkeypatch.delenv("CONNECT_CONTENT_GUID", raising=False)

    assert share_server("chat", share_chat().agent, None, IdleSession()) is None


async def test_a_session_without_a_connect_token_cannot_share(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Connect adds the token to each request; without one there's no viewer
    # to publish as.
    share_connect(monkeypatch)
    s = share_chat()
    returned: list[str | None] = []
    session = ShareSession(
        lambda session: returned.append(s.server(session)), token=None
    )
    await session.start()

    assert returned == [None]
    assert session.inserts == []
    await session.close()


async def test_a_viewer_who_can_share_gets_the_share_script(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, session = await open_session(monkeypatch)

    # A session reconnected after the integration restart keeps its page, so
    # the previous process's UI is replaced rather than added to.
    assert session.removes == [".commons-share-config, .commons-share-toolbar"]
    assert [selector for selector, _ in session.inserts] == [
        "body",
        SHINYCHAT_TOOLBAR_SELECTOR,
    ]
    assert 'id="chat_share_open"' in session.inserts[1][1]
    assert "commons-share-toolbar" in session.inserts[1][1]
    html = session.inserts[0][1]
    assert 'class="commons-share-config"' in html
    assert 'data-output-input="chat_share_output"' in html
    assert any(
        dep["name"] == "commons-share"
        for insert in session.messages("shiny-insert-ui")
        for dep in insert["content"]["deps"]
    )
    await session.close()


async def test_a_viewer_whose_role_cant_publish_gets_no_share_buttons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, session = await open_session(monkeypatch, token="bob-session")

    assert session.inserts == []
    await session.close()


async def test_only_the_session_that_attaches_an_integration_may_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = share_connect(monkeypatch)
    connect.associations = []
    s = share_chat()

    first = ShareSession(s.server)
    await first.start()
    assert first.messages("allowReconnect") == ["force"]
    assert connect.associations == ["publisher"]
    await first.close()

    # Another session, in the process Connect restarted, finds it attached.
    later = ShareSession(s.server)
    await later.start()
    assert later.messages("allowReconnect") == []
    assert later.inserts
    await later.close()


async def test_an_app_that_cant_get_an_integration_shows_no_share_buttons(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    connect = share_connect(monkeypatch)
    connect.associations = []
    connect.fail["PUT content/app/oauth/integrations/associations"] = 403
    s = share_chat()
    session = ShareSession(s.server)

    with caplog.at_level(logging.WARNING):
        await session.start()

    assert session.inserts == []
    assert "sharing is off" in caplog.text
    # A page that sends a share anyway is ignored.
    await session.set_inputs(chat_share_output={"id": s.output_id, "nonce": 1})
    assert "POST content" not in connect.requests
    assert session.modals == []
    await session.close()


async def test_a_first_share_publishes_a_copy_that_stays_once_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect, s, session = await open_session(monkeypatch)
    await open_output_share(session, s)

    for request in ("POST content", "POST content/copy1/bundles"):
        assert request in connect.requests
    assert "POST content/copy1/deploy" in connect.requests
    # The copy is the viewer's, not the app owner's.
    assert connect.content["copy1"]["owner_guid"] == "ada"
    assert connect.content["copy1"]["title"] == "Which regions?"
    receipt = s.receipt()
    assert receipt is not None
    assert receipt["guid"] == "copy1"
    assert isinstance(receipt["fingerprint"], str)
    assert s.chat.history.saves > 0
    link = session.output("chat_share_link")
    assert link is not None
    assert 'data-url="https://connect.example.com/content/copy1/"' in link
    assert "Share “Which regions?”" in session.modals[-1]

    await session.set_inputs(chat_share_copy=1)
    await session.set_inputs(chat_share_done=1)
    assert "DELETE content/copy1" not in connect.requests
    receipt = s.receipt()
    assert receipt is not None
    assert receipt["guid"] == "copy1"
    await session.close()


async def test_a_first_share_closed_before_anyone_could_use_it_is_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect, s, session = await open_session(monkeypatch)
    await open_output_share(session, s)
    await session.set_inputs(chat_share_done=1)

    assert "DELETE content/copy1" in connect.requests
    assert "copy1" not in connect.content
    assert s.receipt() is None
    await session.close()


async def test_sharing_again_reuses_the_copy_or_replaces_one_thats_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect, s, session = await open_session(monkeypatch, app_access="logged_in")
    await open_output_share(session, s)
    await session.set_inputs(chat_share_copy=1, chat_share_done=1)

    connect.requests.clear()
    await open_output_share(session, s, nonce=2)
    assert "GET content/copy1" in connect.requests
    assert "GET content/copy1/permissions" in connect.requests
    assert "POST content" not in connect.requests
    # Nothing changed, so nothing is redeployed or offered for update.
    assert "POST content/copy1/bundles" not in connect.requests
    assert session.output("chat_share_status") is None
    assert "Done" in session.modals[-1]
    await session.set_inputs(chat_share_access="app")
    receipt = s.receipt()
    assert receipt is not None
    assert receipt["general"] == "app"
    await session.set_inputs(chat_share_done=2)

    # The replacement starts restricted, without the old copy's access.
    del connect.content["copy1"]
    await open_output_share(session, s, nonce=3)
    assert "POST content" in connect.requests
    assert "POST content/copy2/bundles" in connect.requests
    receipt = s.receipt()
    assert receipt is not None
    assert receipt["guid"] == "copy2"
    assert "general" not in receipt
    assert session.input_messages("chat_share_access")[-1]["value"] == ["restricted"]
    await session.close()


async def test_a_copy_that_cant_be_read_for_now_isnt_replaced(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    connect, s, session = await open_session(monkeypatch)
    await open_output_share(session, s)
    await session.set_inputs(chat_share_copy=1, chat_share_done=1)

    connect.requests.clear()
    connect.fail["GET content/copy1"] = 503
    with caplog.at_level(logging.WARNING):
        await open_output_share(session, s, nonce=2)

    assert "Sharing on Posit Connect failed." in caplog.text
    assert "POST content" not in connect.requests
    receipt = s.receipt()
    assert receipt is not None
    assert receipt["guid"] == "copy1"
    # Without a link, the dialog gives way to the reason.
    assert "Couldn't share to Posit Connect. Try again." in session.modals[-1]
    await session.close()


async def test_general_access_follows_an_app_open_to_everyone_signed_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect, s, session = await open_session(monkeypatch, app_access="logged_in")
    await open_output_share(session, s)

    # The app turns out to be open, so the dialog offers to match it.
    offered = session.input_messages("chat_share_access")[-1]
    assert "Anyone who can access this app" in str(offered)

    await session.set_inputs(chat_share_access="app")
    assert connect.content["copy1"]["access_type"] == "logged_in"
    # Nobody is granted one by one.
    assert connect.viewers("copy1") == []
    receipt = s.receipt()
    assert receipt is not None
    assert receipt["general"] == "app"
    note = session.output("chat_share_note")
    assert note is not None
    assert "Anyone signed in to Posit Connect" in note

    await session.set_inputs(chat_share_access="restricted")
    assert connect.content["copy1"]["access_type"] == "acl"
    receipt = s.receipt()
    assert receipt is not None
    assert receipt["general"] == "restricted"
    await session.close()


async def test_an_app_that_lists_its_people_isnt_offered_as_general_access(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    connect, s, session = await open_session(monkeypatch)
    await open_output_share(session, s)

    assert "Anyone who can access this app" not in session.modals[-1]
    assert not any(
        "Anyone who can access this app" in str(message)
        for message in session.input_messages("chat_share_access")
    )
    # A page that sends the choice anyway changes nothing.
    with caplog.at_level(logging.WARNING):
        await session.set_inputs(chat_share_access="app")
    assert connect.content["copy1"]["access_type"] == "acl"
    assert connect.viewers("copy1") == []
    receipt = s.receipt()
    assert receipt is not None
    assert "general" not in receipt
    await session.close()


async def test_a_quick_second_access_change_waits_for_the_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect, s, session = await open_session(monkeypatch, app_access="logged_in")
    await open_output_share(session, s)

    session.conn.cause_receive(
        '{"method": "update", "data": {"chat_share_access": "app"}}'
    )
    await session.set_inputs(chat_share_access="restricted")

    assert connect.content["copy1"]["access_type"] == "acl"
    receipt = s.receipt()
    assert receipt is not None
    assert receipt["general"] == "restricted"
    await session.close()


async def test_a_failed_access_change_is_rolled_back(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    connect, s, session = await open_session(monkeypatch, app_access="logged_in")
    await open_output_share(session, s)

    connect.fail["PATCH content/copy1"] = 500
    with caplog.at_level(logging.WARNING):
        await session.set_inputs(chat_share_access="app")

    assert "Changing who can see the copy on Posit Connect failed." in caplog.text
    assert connect.content["copy1"]["access_type"] == "acl"
    receipt = s.receipt()
    assert receipt is not None
    assert "general" not in receipt
    status = session.output("chat_share_status")
    assert status is not None
    assert "Couldn't share to Posit Connect." in status
    note = session.output("chat_share_note")
    assert note is not None
    assert "Only people with access" in note
    assert session.input_messages("chat_share_access")[-1] == {"value": ["restricted"]}
    await session.close()


async def test_an_access_change_that_fails_late_leaves_the_next_dialog_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed change isn't undone in a dialog opened for another copy since.

    The browser sends a changed selector back as the viewer's choice, so
    undoing it there would open that copy to everyone who can use the app.
    """
    from commons._ui import _share

    connect, s, session = await open_session(monkeypatch, app_access="logged_in")
    write_notes(s, "EMEA leads.")
    await open_output_share(session, s)
    await session.set_inputs(chat_share_access="app")
    assert connect.content["copy1"]["access_type"] == "logged_in"

    release = threading.Event()
    set_access = _share.set_access

    def delayed(*args: Any) -> Any:
        assert release.wait(timeout=30)
        return set_access(*args)

    monkeypatch.setattr(_share, "set_access", delayed)
    connect.fail["PATCH content/copy1"] = 500
    _send(session, chat_share_access="restricted")
    _send(session, chat_share_done=1)
    earlier = len(session.input_messages("chat_share_access"))
    _send(session, chat_artifact_share={"artifact": "notes", "nonce": 1})
    await _until(lambda: "copy2" in connect.content)
    release.set()
    await session.settle()

    messages = session.input_messages("chat_share_access")[earlier:]
    selected = [message["value"] for message in messages]
    assert ["restricted"] in selected
    assert ["app"] not in selected
    await session.close()


@pytest.mark.parametrize("ending", ["done", "abandoned", "session"])
async def test_the_viewers_connect_client_closes_when_the_share_ends(
    monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    connect, s, session = await open_session(monkeypatch)
    visitors = _record_visitors(monkeypatch)
    await open_output_share(session, s)
    # The dialog's later calls need the client.
    assert [visitor._http.is_closed for visitor in visitors] == [False]

    if ending == "done":
        await session.set_inputs(chat_share_copy=1, chat_share_done=1)
    elif ending == "abandoned":
        await session.set_inputs(chat_share_done=1)
        assert "copy1" not in connect.content
    else:
        await session.close()

    assert [visitor._http.is_closed for visitor in visitors] == [True]
    if ending != "session":
        await session.close()


async def test_the_viewers_connect_client_outlasts_a_dialog_closed_mid_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A kept copy finishes publishing after its dialog closes, then lets go."""
    connect, s, session = await open_session(monkeypatch)
    visitors = _record_visitors(monkeypatch)
    connect.unknown_polls = 1_000_000

    _send(session, chat_share_output={"id": s.output_id, "nonce": 1})
    await _until(lambda: "POST content/copy1/deploy" in connect.requests)
    _send(session, chat_share_copy=1)
    _send(session, chat_share_done=1)
    await _until(lambda: session.conn._queue.empty())
    await _tick()
    assert [visitor._http.is_closed for visitor in visitors] == [False]
    connect.unknown_polls = 0
    await session.settle()

    receipt = s.receipt()
    assert receipt is not None
    assert "fingerprint" in receipt
    assert [visitor._http.is_closed for visitor in visitors] == [True]
    await session.close()


async def test_a_share_made_while_an_answer_streams_is_saved_once_it_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """shinychat never replaces an exchange it has saved, so saving one part-way
    through would lose the rest of its answer.
    """
    _, s, session = await open_session(monkeypatch)
    s.chat.latest_message_stream.state.set("running")
    await open_output_share(session, s)
    assert s.chat.history.saves == 0
    assert "fingerprint" in (s.receipt() or {})

    async with reactive.lock():
        s.chat.latest_message_stream.state.set("success")
        await reactive.flush()
    await session.settle()
    assert s.chat.history.saves == 1
    await session.close()


@pytest.mark.parametrize("second", ["busy", "streaming", "gone"])
async def test_a_share_whose_dialog_was_replaced_still_ends(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, second: str
) -> None:
    """A message about a second share replaces the dialog of the first.

    Nothing can close that dialog any more, so its share ends with its
    publish, and a failure is reported as a notification.
    """
    connect, s, session = await open_session(monkeypatch)
    visitors = _record_visitors(monkeypatch)
    connect.unknown_polls = 1_000_000

    _send(session, chat_share_output={"id": s.output_id, "nonce": 1})
    await _until(lambda: "POST content/copy1/deploy" in connect.requests)
    if second == "streaming":
        s.chat.latest_message_stream.state.set("running")
    id = s.output_id if second == "busy" else "0123456789abcdef"
    _send(session, chat_share_output={"id": id, "nonce": 2})
    await _until(lambda: len(session.modals) == 2)
    connect.task_code = 1
    connect.unknown_polls = 0
    with caplog.at_level(logging.WARNING):
        await session.settle()

    assert [visitor._http.is_closed for visitor in visitors] == [True]
    assert any(SHARE_ERROR_MESSAGES["deploy"] in html for html in _notified(session))
    await session.close()


async def test_the_viewers_connect_client_outlasts_calls_nothing_waits_for(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A search replaced by the next keystroke, and a person still being read
    after another's read failed, use the client until they finish.
    """
    from commons._ui import _share

    connect, s, session = await open_session(monkeypatch, app_access="logged_in")
    await open_output_share(session, s)
    await session.set_inputs(chat_share_copy=1, chat_share_done=1)
    connect.permissions["copy1"] = [
        {"id": f"p-{guid}", "principal_guid": guid, "principal_type": "user"}
        for guid in ("gone", "olive")
    ]
    visitors = _record_visitors(monkeypatch)
    release = threading.Event()
    waiting: list[str] = []
    principal, search_principals = _share.principal, _share.search_principals

    def slow_principal(client: Any, kind: str, guid: str) -> Any:
        if guid == "gone":
            raise RuntimeError("unreadable")
        waiting.append("person")
        assert release.wait(timeout=30)
        return principal(client, kind, guid)

    def slow_search(client: Any, query: str) -> Any:
        waiting.append("search")
        assert release.wait(timeout=30)
        return search_principals(client, query)

    monkeypatch.setattr(_share, "principal", slow_principal)
    monkeypatch.setattr(_share, "search_principals", slow_search)
    with caplog.at_level(logging.WARNING):
        _send(session, chat_share_output={"id": s.output_id, "nonce": 2})
        await _until(lambda: "person" in waiting and visitors != [])
        _send(session, chat_share_search="olive")
        await _until(lambda: "search" in waiting)
        _send(session, chat_share_search="o")
        _send(session, chat_share_done=2)
        await _until(lambda: session.conn._queue.empty())
        for _ in range(30):
            await _tick()
        assert [visitor._http.is_closed for visitor in visitors] == [False]
        release.set()
        await session.settle()

    assert [visitor._http.is_closed for visitor in visitors] == [True]
    await session.close()


async def test_a_person_removed_from_the_copy_loses_their_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect, s, session = await open_session(monkeypatch)
    await open_output_share(session, s)
    await session.set_inputs(chat_share_search="olive")
    await session.set_inputs(chat_share_add={"guid": "olive", "nonce": 1})
    assert connect.viewers("copy1") == ["olive"]
    # Someone already on the copy isn't offered again.
    await session.set_inputs(chat_share_search="olive")
    assert "Olive" not in (session.output("chat_share_results") or "")

    await session.set_inputs(chat_share_remove={"guid": "olive", "nonce": 2})

    assert connect.viewers("copy1") == []
    people = session.output("chat_share_people")
    assert people is not None
    assert "Olive" not in people
    await session.close()


async def test_the_people_search_offers_only_those_who_can_open_the_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect, s, session = await open_session(monkeypatch)
    connect.users["grace"] = {
        "guid": "grace",
        "username": "grace",
        "first_name": "Grace",
        "last_name": "Hopper",
        "email": "grace@example.com",
        "user_role": "viewer",
    }
    await open_output_share(session, s)

    # Grace is on the server but can't open the app.
    await session.set_inputs(chat_share_search="grace")
    assert session.output("chat_share_results") is not None
    assert "No one with access to this app matches." in (
        session.output("chat_share_results") or ""
    )
    assert "GET users" not in connect.requests
    await session.close()


async def test_an_app_open_to_everyone_searches_the_whole_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = share_connect(monkeypatch)
    connect.content["app"]["access_type"] = "logged_in"
    s = share_chat()
    session = ShareSession(s.server)
    await session.start()
    await open_output_share(session, s)

    await session.set_inputs(chat_share_search="zed")
    assert "GET users" in connect.requests
    assert "No one matches." in (session.output("chat_share_results") or "")
    # The viewer owns the copy, so they aren't offered.
    await session.set_inputs(chat_share_search="ada")
    assert "No one matches." in (session.output("chat_share_results") or "")

    await session.set_inputs(chat_share_search="b")
    # A single letter is too little to search on.
    assert session.output("chat_share_results") is None
    await session.close()


async def test_an_output_still_streaming_asks_the_viewer_to_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect, s, session = await open_session(monkeypatch)
    s.chat.latest_message_stream.state.set("running")

    await session.set_inputs(chat_share_output={"id": "0123456789abcdef", "nonce": 1})

    assert "POST content" not in connect.requests
    assert "Wait for the answer to finish." in session.modals[-1]
    await session.close()


async def test_an_output_no_longer_in_the_conversation_cant_be_shared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect, _, session = await open_session(monkeypatch)

    await session.set_inputs(chat_share_output={"id": "0123456789abcdef", "nonce": 1})

    assert "POST content" not in connect.requests
    assert "no longer in the conversation" in session.modals[-1]
    await session.close()


async def test_an_expired_connect_session_tells_the_viewer_to_reload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect, s, session = await open_session(monkeypatch)
    connect.fail["POST oauth/integrations/credentials"] = "session"

    await open_output_share(session, s)

    assert "POST content" not in connect.requests
    assert SHARE_ERROR_MESSAGES["session"] in session.modals[-1]
    await session.close()


async def test_a_second_share_waits_for_the_copy_being_published(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect, s, session = await open_session(monkeypatch)
    connect.unknown_polls = 1_000_000

    session.conn.cause_receive(
        json.dumps(
            {
                "method": "update",
                "data": {"chat_share_output": {"id": s.output_id, "nonce": 1}},
            }
        )
    )
    for _ in range(200):
        if "POST content/copy1/deploy" in connect.requests:
            break
        await _tick()
    await _tick()
    session.conn.cause_receive(
        json.dumps(
            {
                "method": "update",
                "data": {"chat_share_output": {"id": s.output_id, "nonce": 2}},
            }
        )
    )
    for _ in range(200):
        if "A copy is still being published." in "".join(session.modals):
            break
        await _tick()

    assert "A copy is still being published." in session.modals[-1]
    # The open dialog's update button doesn't start a second deploy either.
    _send(session, chat_share_update=1)
    await _tick()
    connect.unknown_polls = 0
    await session.settle()
    assert connect.requests.count("POST content/copy1/bundles") == 1
    await session.close()


async def test_a_first_share_closed_while_publishing_is_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copy closed mid-deploy is deleted, and the finished deploy keeps no receipt.

    Otherwise the conversation would point at content that no longer exists.
    """
    connect, s, session = await open_session(monkeypatch)
    connect.unknown_polls = 1_000_000

    _send(session, chat_share_output={"id": s.output_id, "nonce": 1})
    await _until(lambda: "POST content/copy1/deploy" in connect.requests)
    _send(session, chat_share_done=1)
    await _until(lambda: "DELETE content/copy1" in connect.requests)
    connect.unknown_polls = 0
    await session.settle()

    assert "copy1" not in connect.content
    assert s.receipt() is None
    await session.close()


async def test_a_first_share_closed_as_its_copy_opens_is_not_published(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dialog closed between the copy opening and its deploy uploads nothing.

    The copy is being deleted, so an upload would race the delete and could
    leave a published copy nobody asked for.
    """
    from commons._ui import _share

    connect, s, session = await open_session(monkeypatch)
    shown = _share.user_principal

    def close_dialog(user: dict[str, Any]) -> dict[str, Any]:
        # The dialog shows the copy's owner once it opens.
        _send(session, chat_share_done=1)
        return shown(user)

    monkeypatch.setattr(_share, "user_principal", close_dialog)
    await open_output_share(session, s)

    assert "DELETE content/copy1" in connect.requests
    assert "POST content/copy1/bundles" not in connect.requests
    assert s.receipt() is None
    await session.close()


async def test_a_first_share_closed_before_its_copy_exists_is_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dialog closed while the copy is being made deletes it once it exists."""
    connect, s, session = await open_session(monkeypatch)
    release = _delay_share_open(monkeypatch)

    _send(session, chat_share_output={"id": s.output_id, "nonce": 1})
    _send(session, chat_share_done=1)
    await _until(lambda: session.conn._queue.empty())
    await _tick()
    release.set()
    await session.settle()

    assert "DELETE content/copy1" in connect.requests
    assert "POST content/copy1/bundles" not in connect.requests
    assert s.receipt() is None
    await session.close()


async def test_an_access_choice_made_before_the_copy_opens_is_applied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """General access chosen while the copy is still being made reaches the copy."""
    connect, s, session = await open_session(monkeypatch, app_access="logged_in")
    release = _delay_share_open(monkeypatch)

    _send(session, chat_share_output={"id": s.output_id, "nonce": 1})
    _send(session, chat_share_access="app")
    await _until(lambda: session.conn._queue.empty())
    await _tick()
    release.set()
    await session.settle()

    assert connect.content["copy1"]["access_type"] == "logged_in"
    receipt = s.receipt()
    assert receipt is not None
    assert receipt["general"] == "app"
    await session.close()


async def test_a_failed_read_of_the_apps_people_offers_no_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the app's list, the search offers no one rather than the server.

    Searching the whole server would offer people who can't open the app.
    """
    connect, s, session = await open_session(monkeypatch)
    connect.users["grace"] = {
        "guid": "grace",
        "username": "grace",
        "first_name": "Grace",
        "last_name": "Hopper",
        "email": "grace@example.com",
        "user_role": "viewer",
    }
    connect.fail["GET content/app/permissions"] = 500
    await open_output_share(session, s)

    await session.set_inputs(chat_share_search="grace")
    assert "GET users" not in connect.requests
    results = session.output("chat_share_results") or ""
    assert "No one with access to this app matches." in results
    assert "Grace" not in results
    await session.close()


@pytest.mark.parametrize("step", ["add", "remove", "load people", "search"])
async def test_a_failed_change_to_who_can_see_the_copy_says_so(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, step: str
) -> None:
    """Each failed call behind the people list reports the failure in the dialog."""
    connect, s, session = await open_session(monkeypatch, app_access="logged_in")
    await open_output_share(session, s)
    await session.set_inputs(chat_share_copy=1)
    with caplog.at_level(logging.WARNING):
        if step == "load people":
            await session.set_inputs(chat_share_done=1)
            connect.fail["GET content/copy1/permissions"] = 500
            await open_output_share(session, s, nonce=2)
        elif step == "search":
            connect.fail["GET users"] = 500
            await session.set_inputs(chat_share_search="olive")
        else:
            await session.set_inputs(chat_share_search="olive")
            if step == "add":
                connect.fail["POST content/copy1/permissions"] = 500
            await session.set_inputs(chat_share_add={"guid": "olive", "nonce": 1})
            if step == "remove":
                connect.fail["DELETE content/copy1/permissions/p1"] = 500
                await session.set_inputs(
                    chat_share_remove={"guid": "olive", "nonce": 2}
                )

    assert "Couldn't" in (session.output("chat_share_status") or "")
    await session.close()


async def test_a_deploy_that_fails_after_the_dialog_closes_notifies_the_viewer(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With the dialog gone, a failed deploy is reported as a notification."""
    connect, s, session = await open_session(monkeypatch)
    connect.unknown_polls = 1_000_000

    _send(session, chat_share_output={"id": s.output_id, "nonce": 1})
    await _until(lambda: "POST content/copy1/deploy" in connect.requests)
    # Copying the link keeps the copy when the dialog closes.
    _send(session, chat_share_copy=1)
    _send(session, chat_share_done=1)
    await _until(lambda: session.conn._queue.empty())
    await _tick()
    connect.task_code = 1
    connect.unknown_polls = 0
    with caplog.at_level(logging.WARNING):
        await session.settle()

    assert any(SHARE_ERROR_MESSAGES["deploy"] in html for html in _notified(session))
    await session.close()


def _send(session: ShareSession, **inputs: Any) -> None:
    """Send inputs without waiting for the work they start."""
    session.conn.cause_receive(json.dumps({"method": "update", "data": inputs}))


async def _until(condition: Callable[[], bool]) -> None:
    for _ in range(500):
        if condition():
            return
        await _tick()
    raise AssertionError("the condition never held")


def _delay_share_open(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    """Hold each copy's opening until the returned event is set."""
    from commons._ui import _share

    release = threading.Event()
    share_open = _share.share_open

    def delayed(*args: Any) -> Any:
        assert release.wait(timeout=30)
        return share_open(*args)

    monkeypatch.setattr(_share, "share_open", delayed)
    return release


def _notified(session: ShareSession) -> list[str]:
    """The HTML of each notification shown, in order."""
    return [
        n["message"]["html"]
        for n in session.messages("notification")
        if n.get("type") == "show"
    ]


def _record_visitors(monkeypatch: pytest.MonkeyPatch) -> list[ConnectClient]:
    """The client each share opens to act as the viewer, in order."""
    from commons._ui import _share

    visitors: list[ConnectClient] = []
    share_open = _share.share_open

    def recorded(*args: Any) -> Any:
        opened = share_open(*args)
        visitors.append(opened.visitor)
        return opened

    monkeypatch.setattr(_share, "share_open", recorded)
    return visitors


async def _tick() -> None:
    await asyncio.sleep(0.01)


def write_notes(s: ShareChat, body: str) -> None:
    """Write the document ``notes`` as the agent would, and wait for its render."""
    from commons._artifacts._store import Committed

    store = s.agent._artifacts
    assert store is not None
    source = f"---\ntitle: Regional notes\n---\n\n{body}\n"
    committed = store.commit("notes", "Regional notes", source)
    assert isinstance(committed, Committed)
    committed.rendered.result(timeout=60)


async def test_a_document_is_shared_and_offers_an_update_once_it_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect, s, session = await open_session(monkeypatch)
    write_notes(s, "EMEA leads.")

    await session.set_inputs(chat_artifact_share={"artifact": "notes", "nonce": 1})
    assert "Share “Regional notes”" in session.modals[-1]
    assert connect.content["copy1"]["title"] == "Regional notes"
    assert b"EMEA leads." in _unpacked(connect.bundles[-1])
    await session.set_inputs(chat_share_copy=1, chat_share_done=1)

    await session.set_inputs(chat_artifact_share={"artifact": "notes", "nonce": 2})
    assert session.output("chat_share_status") is None
    await session.set_inputs(chat_share_done=2)

    write_notes(s, "APAC leads.")
    await session.set_inputs(chat_artifact_share={"artifact": "notes", "nonce": 3})
    status = session.output("chat_share_status")
    assert status is not None
    assert "The document has changed since this copy was published." in status
    assert 'data-input="chat_share_update"' in status

    bundles = len(connect.bundles)
    await session.set_inputs(chat_share_update=1)
    assert len(connect.bundles) == bundles + 1
    assert b"APAC leads." in _unpacked(connect.bundles[-1])
    assert session.output("chat_share_status") is None
    assert "copy2" not in connect.content
    await session.close()


async def test_a_document_share_publishes_the_document_it_was_opened_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Switching conversations while the copy opens doesn't change what it shows.

    Document ids repeat between conversations, so reading the document by id
    then would show the other conversation's to the people this copy is for.
    """
    connect, s, session = await open_session(monkeypatch)
    write_notes(s, "EMEA leads.")
    release = _delay_share_open(monkeypatch)

    _send(session, chat_artifact_share={"artifact": "notes", "nonce": 1})
    await _until(lambda: session.modals != [])
    store = s.agent._artifacts
    assert store is not None
    store.reset()
    s.chat.history.conversation.set("another")
    write_notes(s, "Layoffs planned.")
    release.set()
    await session.settle()

    page = _unpacked(connect.bundles[-1])
    assert b"EMEA leads." in page
    assert b"Layoffs planned." not in page
    await session.close()


async def test_a_document_still_being_written_isnt_offered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from commons._artifacts._store import Artifact, Version

    connect, s, session = await open_session(monkeypatch)
    store = s.agent._artifacts
    assert store is not None
    store.artifacts["notes"] = Artifact(
        "notes", "Notes", versions=[Version("", None)], status="writing"
    )

    await session.set_inputs(chat_artifact_share={"artifact": "notes", "nonce": 1})

    assert "POST content" not in connect.requests
    assert session.modals == []
    await session.close()


def _unpacked(archive: bytes) -> bytes:
    import io
    import tarfile

    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        member = tar.extractfile("index.html")
        assert member is not None
        return member.read()


async def test_receipts_follow_the_conversation_not_its_turns() -> None:
    history = FakeHistory()
    history.conversation.set(None)
    receipts = ShareReceipts(history)
    await reactive.flush()
    content = {"guid": "g", "content_url": "u", "dashboard_url": "d"}

    history.conversation.set("a")
    await reactive.flush()
    receipts.remember(
        ShareTarget("conversation", "conversation", "", None, conversation="a"), content
    )
    values = history.values()
    assert values["commons_shares"]["conversation"]["guid"] == "g"

    # A share that finishes in another conversation isn't kept.
    receipts.remember(
        ShareTarget("document", "document:x", "", None, conversation="b"), content
    )
    assert receipts.get("document:x") is None

    # A new chat starts without them.
    history.conversation.set(None)
    await reactive.flush()
    assert receipts.get("conversation") is None

    history.conversation.set("a")
    history.restore(values)
    await reactive.flush()
    receipt = receipts.get("conversation")
    assert receipt is not None
    assert receipt["guid"] == "g"


async def test_the_chat_server_offers_sharing_on_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import commons

    share_connect(monkeypatch)
    s = share_chat()
    chats: list[Any] = []
    session = ShareSession(
        lambda session: chats.append(commons.ui.server("chat", s.agent))
    )
    await session.start()

    assert [selector for selector, _ in session.inserts] == [
        "body",
        SHINYCHAT_TOOLBAR_SELECTOR,
    ]
    # A document opens the drawer, whose share button sets the input the
    # dialog reads.
    write_notes(s, "EMEA leads.")
    await session.settle()
    sent = json.dumps(session.conn.sent)
    assert 'share-input=\\"chat_artifact_share\\"' in sent
    # The button stays hidden until the page finds the document can be shared.
    button = re.search(r"<button[^>]*commons-artifact-share[^>]*>", _html(session))
    assert button is not None
    assert re.search(r"\shidden[\s>=]", button.group(0))
    await session.close()


def _html(session: ShareSession) -> str:
    """Every string the server sent, joined."""

    def strings(value: Any) -> list[str]:
        if isinstance(value, str):
            return [value]
        if isinstance(value, dict):
            return [s for v in value.values() for s in strings(v)]
        if isinstance(value, list):
            return [s for v in value for s in strings(v)]
        return []

    return "".join(strings(session.conn.sent))


def test_receipts_keep_access_choices_and_drop_abandoned_shares() -> None:
    history = FakeHistory()
    receipts = ShareReceipts(history)
    target = ShareTarget("output", "output:x", "", None, conversation="conversation")
    content = {"guid": "g", "content_url": "u", "dashboard_url": "d"}

    receipts.remember(target, content)
    receipts.update(target, {"general": "app"})
    receipts.remember(target, content)
    receipt = receipts.get("output:x")
    assert receipt is not None
    assert receipt["general"] == "app"

    receipts.forget(target)
    assert receipts.get("output:x") is None


def test_the_dialog_shows_who_can_open_the_copy_and_how() -> None:
    owner = {"name": "Ada Lovelace", "detail": "ada@example.com", "guid": "u1"}
    people = [{"name": "Grace", "detail": "grace@example.com", "guid": "u2"}]

    html = str(share_people_ui(owner, people, "remove"))
    assert "Ada Lovelace (you)" in html
    assert "Owner" in html
    assert 'data-guid="u2"' in html

    notes = {
        ("restricted", None): "Only people with access can open it with the link.",
        (
            "app",
            "logged_in",
        ): "Anyone signed in to Posit Connect can open it with the link.",
        ("app", "all"): "Anyone with the link can open it, without signing in.",
    }
    for (access, app_access), text in notes.items():
        assert text in str(share_access_note(access, app_access)).replace("&#39;", "'")

    waiting = str(share_copy_button(None, "copy"))
    assert "disabled" in waiting
    ready = str(share_copy_button("https://c.example.com/x/", "copy"))
    assert 'data-url="https://c.example.com/x/"' in ready
    assert "Copy link" in ready
    assert "disabled" not in ready


def test_the_dialog_shows_placeholders_until_the_people_are_known() -> None:
    loading = str(share_people_ui(None, [], None, loading=True))
    assert 'aria-busy="true"' in loading
    assert len(re.findall("placeholder-glow", loading)) == 2

    done = str(
        share_people_ui({"name": "Ada", "detail": "ada@x.com", "guid": "u1"}, [], None)
    )
    assert "placeholder" not in done
    assert share_status_ui(None) is None


def test_the_people_search_says_when_no_one_matches() -> None:
    assert share_results_ui([], "add") is None
    assert "No one matches." in str(share_results_ui([], "add", "No one matches."))


def test_the_people_search_matches_names_emails_and_group_names() -> None:
    people: list[dict[str, Any]] = [
        {
            "guid": "u1",
            "type": "user",
            "name": "Ada Lovelace",
            "detail": "ada@example.com",
        },
        {
            "guid": "u2",
            "type": "user",
            "name": "Grace Hopper",
            "detail": "grace@example.com",
        },
        {"guid": "g1", "type": "group", "name": "Analysts", "detail": "Group"},
    ]

    def guids(query: str) -> list[str]:
        return [p["guid"] for p in share_filter_people(people, query)]

    assert guids("LOVE") == ["u1"]
    assert guids("example") == ["u1", "u2"]
    assert guids("analy") == ["g1"]
    # A group's detail isn't its name.
    assert guids("group") == []
    assert guids("zed") == []


def test_shinychats_page_still_has_the_toolbar_the_share_button_joins() -> None:
    # The class is private to shinychat; this flags a release that drops it.
    import shinychat

    page = str(shinychat.page_chat("Assistant", id="chat"))
    assert page.count(f'class="{SHINYCHAT_TOOLBAR_SELECTOR.removeprefix(".")}"') == 1
