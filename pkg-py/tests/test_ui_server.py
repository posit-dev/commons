"""The server function: the setup span, the prewarm, and the restore reminder.

Whether prewarm and restore really fire in a running app is `f6e3`'s
end-to-end acceptance. What is pinned here is the wiring: that the callbacks
are registered, and what each one does when it runs.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

# shinychat brings shiny and htmltools with it, so it stands for the extra.
pytest.importorskip("shinychat", reason="commons[shiny] is not installed")

import pandas as pd
import shinychat
from chatlas import Chat
from shiny.session import session_context

import commons
from commons._agent import Agent
from commons._reminders import RESTORED_CONVERSATION_REMINDER, ContentTurnReminder
from tests._agents import new_agent

from ._provider import scripted_chat, text
from ._session import IdleSession


def frame() -> pd.DataFrame:
    return pd.DataFrame(
        {"revenue": [500.0, 900.0, 300.0], "region": ["EMEA", "Americas", "EMEA"]}
    )


def agent_with(client: Chat, **kwargs: Any) -> Agent:
    return new_agent(client, commons.data_source(sales=frame()), **kwargs)


def test_the_client_has_to_be_a_commons_agent() -> None:
    # A plain chatlas chat has none of the citation or provenance handling the
    # surface renders, so it is refused rather than half-served.
    with pytest.raises(TypeError, match="client"):
        commons.ui.server("chat", scripted_chat())  # type: ignore[arg-type]


def test_the_chat_is_wired_to_the_agent() -> None:
    agent = agent_with(scripted_chat())
    session = IdleSession()

    with session_context(session):
        chat = commons.ui.server("chat", agent)

    assert isinstance(chat, shinychat.Chat)
    # shinychat wraps the client it was handed rather than holding it directly.
    wrapper = chat.client
    assert wrapper is not None
    assert wrapper.value is agent


def test_restoring_a_conversation_queues_the_restore_reminder() -> None:
    agent = agent_with(scripted_chat([text("An answer.")]))
    session = IdleSession()
    with session_context(session):
        chat = commons.ui.server("chat", agent)

    # shinychat fires these when it has replayed a stored conversation.
    for callback in chat.history._restore_callbacks:
        callback({})

    agent.chat("A question.", echo="none")
    reminders = [
        content.text
        for content in agent.get_turns()[0].contents
        if isinstance(content, ContentTurnReminder)
    ]
    assert RESTORED_CONVERSATION_REMINDER in reminders


def test_prewarm_runs_when_the_session_first_goes_idle(tmp_path: Path) -> None:
    notes = tmp_path / "notes.md"
    notes.write_text("# Revenue\n\nRevenue means booked revenue.", encoding="utf-8")
    agent = agent_with(
        scripted_chat(), context_layer=commons.context_layer(files=[notes])
    )
    layer = agent._context_layer
    assert layer is not None
    session = IdleSession()

    with session_context(session):
        commons.ui.server("chat", agent)

    # Warming is what the first question would otherwise pay for, so nothing
    # is built until the app has served its first page.
    assert layer._store_cache is None
    # once=True: warming fires on the first idle only, not on every flush.
    assert [once for _, once in session.idle_callbacks] == [True]
    session.go_idle()
    assert layer._store_cache is not None
    assert session.idle_callbacks == []


def test_a_failed_prewarm_is_logged_rather_than_stopping_the_app(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    pins = pytest.importorskip("pins")
    board = pins.board_folder(str(tmp_path))
    board.pin_write({"not": "a frame"}, "sales-pin", type="json")
    agent = new_agent(
        scripted_chat(), commons.data_source(board, tables={"sales": "sales-pin"})
    )
    session = IdleSession()
    with session_context(session):
        commons.ui.server("chat", agent)

    # A cold cache is worth a log entry; an error escaping the callback would
    # take the app down with it.
    with caplog.at_level(logging.WARNING, logger="commons._ui._server"):
        session.go_idle()
    assert "not a data frame" in caplog.text


def test_extra_kwargs_are_passed_to_shinychat() -> None:
    agent = agent_with(scripted_chat())
    session = IdleSession()

    with session_context(session):
        chat = commons.ui.server("chat", agent, on_error="unhandled")

    assert chat.on_error == "unhandled"


def test_a_saved_conversation_keeps_its_documents() -> None:
    # A document is restored lazily, so the source survives a save and a
    # restore without being rendered in between.
    agent = agent_with(scripted_chat())
    store = agent._artifacts
    assert store is not None
    saved = {"sales": {"title": "Sales", "sources": ["# Sales"]}}
    session = IdleSession()
    with session_context(session):
        chat = commons.ui.server("chat", agent)

    for callback in chat.history._restore_callbacks:
        callback({"commons_artifacts": saved})
    values: dict[str, Any] = {}
    for callback in chat.history._save_callbacks:
        callback(values)

    assert values["commons_artifacts"] == saved


def test_document_links_open_the_drawer_of_their_own_chat() -> None:
    agent = agent_with(scripted_chat())
    store = agent._artifacts
    assert store is not None
    session = IdleSession()
    with session_context(session):
        commons.ui.server("chat", agent)

    # A link in the chat names the input that opens its document, so two
    # chats on one page each open their own drawer.
    assert store.link_input == session.ns("chat_artifact_open")
    assert store.link_view == session.ns("chat")


def test_the_drawer_view_has_a_place_for_each_part() -> None:
    from commons._ui._server import artifact_view_ui

    html = str(artifact_view_ui("chat"))
    assert html.startswith('<commons-artifact-view view="chat">')
    for part in ("status", "notice", "body"):
        assert f"commons-artifact-{part}" in html


class _RecordingSession(IdleSession):
    """An idle session that keeps the custom messages sent to the page."""

    def __init__(self) -> None:
        super().__init__()
        self.messages: list[tuple[str, Any]] = []
        self.ended: list[Callable[[], Any]] = []

    async def send_custom_message(self, type: str, message: Any) -> None:
        self.messages.append((type, message))

    def on_ended(self, fn: Callable[[], Any]) -> Callable[[], None]:  # type: ignore[override]
        self.ended.append(fn)
        return lambda: None

    def end(self) -> None:
        for fn in self.ended:
            fn()


async def test_an_ended_session_stops_taking_the_agents_documents() -> None:
    """An agent shared across sessions sends its documents to the newest one.

    When an older session ends, the newer one keeps the documents. When the
    one receiving them ends, the agent stops queueing events for a page that
    is gone.
    """
    agent = agent_with(scripted_chat())
    store = agent._artifacts
    assert store is not None
    first, second = _RecordingSession(), _RecordingSession()
    with session_context(first):
        commons.ui.server("chat", agent)
    with session_context(second):
        commons.ui.server("chat", agent)
    newest = store.listener

    first.end()
    assert store.listener is newest

    second.end()
    assert store.listener is None


async def test_document_events_reach_the_drawer_in_order() -> None:
    import asyncio

    agent = agent_with(scripted_chat())
    store = agent._artifacts
    assert store is not None
    session = _RecordingSession()
    with session_context(session):
        commons.ui.server("chat", agent)
    listener = store.listener
    assert listener is not None

    # Events come from a document's own thread, so they go through the loop. In
    # debug mode the loop refuses to be touched from another thread.
    asyncio.get_running_loop().set_debug(True)
    await asyncio.to_thread(listener, {"type": "status", "id": "a", "status": "x"})
    await asyncio.to_thread(listener, {"type": "thumbnail", "id": "a", "src": ""})
    for _ in range(20):
        if len(session.messages) == 2:
            break
        await asyncio.sleep(0.01)

    sent = [(t, m["type"], m["view"]) for t, m in session.messages]
    assert sent == [
        ("commons-artifact", "status", session.ns("chat")),
        ("commons-artifact", "thumbnail", session.ns("chat")),
    ]


def test_opening_a_document_still_rendering_shows_the_new_version() -> None:
    from commons._artifacts._knit import ArtifactRun
    from commons._artifacts._store import Artifact, artifact_select_event

    run = ArtifactRun(
        "sales", "Sales", resolve=lambda m, a: None, notify=lambda e: None
    )
    run.update("New text.", complete=False)
    artifact = Artifact("sales", "Sales", html=["<p>Old text.</p>"], run=run)
    artifact.status = "running"

    event = artifact_select_event(artifact)

    # The view gets every piece of the version on its way, which the old
    # version's HTML would leave stale.
    assert any("New text." in p["html"] for p in event["pieces"])
    assert not any("Old text." in p["html"] for p in event["pieces"])
    run.cancel()


def test_opening_a_document_being_rewritten_shows_the_rewrite() -> None:
    from commons._artifacts._knit import ArtifactRun
    from commons._artifacts._store import Artifact, artifact_select_event

    rewrite = ArtifactRun(
        "sales", "Sales", resolve=lambda m, a: None, notify=lambda e: None
    )
    rewrite.update("Rewritten text.", complete=False)
    artifact = Artifact("sales", "Sales", html=["<p>Old text.</p>"], status="ready")

    event = artifact_select_event(artifact, rewrite)

    assert event["status"] == "writing"
    assert any("Rewritten text." in p["html"] for p in event["pieces"])
    assert not any("Old text." in p["html"] for p in event["pieces"])
    rewrite.cancel()


def test_opening_a_document_whose_rewrite_was_refused_shows_why() -> None:
    """Reopening a rewrite whose frontmatter was refused keeps the failure.

    The view already showed the failure; reopening it must not swap that
    for an empty view that says it is still writing.
    """
    from commons._artifacts._knit import ArtifactRun
    from commons._artifacts._store import Artifact, artifact_select_event

    rewrite = ArtifactRun(
        "sales", "Sales", resolve=lambda m, a: None, notify=lambda e: None
    )
    rewrite.update("---\nnot: [valid\n---\n\nRewritten text.\n", complete=False)
    artifact = Artifact("sales", "Sales", html=["<p>Old text.</p>"], status="ready")

    event = artifact_select_event(artifact, rewrite)

    assert event["status"] == "failed"
    assert event["error"] == rewrite.front_error
    assert "not valid YAML" in event["error"]
    rewrite.cancel()


class _LiveSession(_RecordingSession):
    """A recording session whose reactive effects run, as a served page's do.

    shiny sets up no effects in a stub session, so a link that opens a
    document would never reach the server.
    """

    def is_stub_session(self) -> bool:  # type: ignore[override]
        return False

    def _increment_busy_count(self) -> None:
        pass

    def _decrement_busy_count(self) -> None:
        pass


async def _drawer_messages(
    session: _RecordingSession, until: Callable[[list[Any]], bool]
) -> list[dict[str, Any]]:
    """The messages sent to the page once ``until`` holds for them."""
    import asyncio

    for _ in range(200):
        if until(session.messages):
            break
        await asyncio.sleep(0.01)
    return [m for _, m in session.messages]


def _drawer_actions(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [m["action"] for m in messages if "action" in m]


async def test_a_new_document_shows_the_drawer_with_its_view() -> None:
    agent = agent_with(scripted_chat())
    store = agent._artifacts
    assert store is not None
    session = _RecordingSession()
    with session_context(session):
        commons.ui.server("chat", agent)
    assert store.listener is not None

    store.listener({"type": "open", "id": "notes", "title": "Notes"})
    messages = await _drawer_messages(session, lambda m: len(m) >= 2)

    # The drawer opens on the view, which the document's events then fill.
    (show,) = _drawer_actions(messages)
    assert show["type"] == "drawer_show"
    assert show["title"] == "Notes"
    assert show["content"].startswith('<commons-artifact-view view="chat">')
    assert messages[-1]["type"] == "open"


async def test_the_drawer_is_filled_only_once() -> None:
    """New content replaces the view, which would reload the document's frame."""
    agent = agent_with(scripted_chat())
    store = agent._artifacts
    assert store is not None
    session = _RecordingSession()
    with session_context(session):
        commons.ui.server("chat", agent)
    assert store.listener is not None

    store.listener({"type": "open", "id": "notes", "title": "Notes"})
    store.listener({"type": "version", "id": "notes", "title": "Notes", "version": 1})
    messages = await _drawer_messages(session, lambda m: len(m) >= 4)

    first, second = _drawer_actions(messages)
    assert "content" in first
    assert second["type"] == "drawer_show"
    assert "content" not in second


@pytest.mark.filterwarnings("error")
@pytest.mark.parametrize("request_", [{"artifact": "missing"}, {}, "notes"])
async def test_a_link_to_an_unknown_document_does_nothing(request_: Any) -> None:
    """A page can hold a link to a document this conversation does not have.

    An error in the click's effect would end the user's session.
    """
    from shiny import reactive

    agent = agent_with(scripted_chat())
    store = agent._artifacts
    assert store is not None
    session = _LiveSession()
    with session_context(session):
        commons.ui.server("chat", agent)
    await reactive.flush()

    session.input[session.ns("chat_artifact_open")]._set(request_)
    await reactive.flush()
    # An event sent after the click arrives alone, so the click sent nothing.
    assert store.listener is not None
    store.listener({"type": "status", "id": "a", "status": "ready"})
    messages = await _drawer_messages(
        session, lambda m: any(x.get("type") == "status" for _, x in m)
    )

    assert [m["type"] for m in messages if "view" in m] == ["status"]


async def test_a_new_conversation_hides_the_drawer() -> None:
    agent = agent_with(scripted_chat())
    store = agent._artifacts
    assert store is not None
    session = _RecordingSession()
    with session_context(session):
        commons.ui.server("chat", agent)
    assert store.listener is not None

    store.listener({"type": "open", "id": "notes", "title": "Notes"})
    store.listener({"type": "reset"})
    messages = await _drawer_messages(session, lambda m: len(m) >= 4)

    # The documents it showed belong to the conversation that was cleared.
    assert [a["type"] for a in _drawer_actions(messages)] == [
        "drawer_show",
        "drawer_hide",
    ]


async def test_opening_a_document_being_rewritten_from_its_link_shows_the_rewrite() -> (
    None
):
    from shiny import reactive

    agent = agent_with(scripted_chat())
    store = agent._artifacts
    assert store is not None
    session = _LiveSession()
    with session_context(session):
        commons.ui.server("chat", agent)
    committed = store.commit("notes", "Notes", "---\ntitle: Notes\n---\n\nHello.\n")
    assert not isinstance(committed, str)
    committed.rendered.result(timeout=60)
    scan = store.scan_handler()
    scan({"type": "open", "id": "notes", "title": "Notes"})
    scan({"type": "delta", "id": "notes", "text": "---\ntitle: Notes\n---\n\nBye.\n"})
    store._streams["notes"].run.update(store._streams["notes"].source, complete=False)

    await reactive.flush()
    before = len(session.messages)
    session.input[session.ns("chat_artifact_open")]._set({"artifact": "notes"})
    await reactive.flush()
    messages = await _drawer_messages(
        session, lambda m: any(x.get("type") == "select" for _, x in m)
    )

    # The link shows the drawer, then the view inside it.
    clicked = messages[before:]
    shows = [
        i
        for i, m in enumerate(clicked)
        if m.get("action", {}).get("type") == "drawer_show"
    ]
    selects = [i for i, m in enumerate(clicked) if m.get("type") == "select"]
    assert shows and selects
    assert shows[0] < selects[0]

    # The link opens the version being written, which is what the view
    # would otherwise go on to patch with pieces it never had.
    (select,) = [m for m in messages if m.get("type") == "select"]
    shown = "".join(p["html"] for p in select["pieces"])
    assert select["status"] == "writing"
    assert "Bye." in shown
    assert "Hello." not in shown
    store.close()


async def test_an_edited_document_shows_the_drawer() -> None:
    """An edit streams no tag, so its version is what opens the drawer."""
    agent = agent_with(scripted_chat())
    store = agent._artifacts
    assert store is not None
    session = _RecordingSession()
    with session_context(session):
        commons.ui.server("chat", agent)
    assert store.listener is not None

    store.listener({"type": "version", "id": "notes", "title": "Notes", "version": 2})
    messages = await _drawer_messages(session, lambda m: len(m) >= 2)

    (show,) = _drawer_actions(messages)
    assert show["type"] == "drawer_show"
    assert show["title"] == "Notes"


async def test_the_drawers_title_follows_the_version_given_back() -> None:
    """A dropped rewrite may have had another title, which would then head the
    version it did not replace."""
    agent = agent_with(scripted_chat())
    store = agent._artifacts
    assert store is not None
    session = _RecordingSession()
    with session_context(session):
        commons.ui.server("chat", agent)
    assert store.listener is not None

    def last_is_restore(sent: list[Any]) -> bool:
        return bool(sent) and sent[-1][1].get("type") == "restore"

    store.listener({"type": "open", "id": "notes", "title": "Sales 2026"})
    store.listener({"type": "restore", "id": "notes", "title": "Sales 2025"})
    messages = await _drawer_messages(session, last_is_restore)

    # An update, since a show would reopen a drawer the user has closed.
    actions = _drawer_actions(messages)
    assert [a["type"] for a in actions] == ["drawer_show", "drawer_update"]
    assert actions[-1]["title"] == "Sales 2025"

    # Another document's title stays when it is the one on view.
    session.messages.clear()
    store.listener({"type": "open", "id": "other", "title": "Other"})
    store.listener({"type": "restore", "id": "notes", "title": "Sales 2025"})
    messages = await _drawer_messages(session, last_is_restore)
    assert [a["title"] for a in _drawer_actions(messages)] == ["Other"]


async def test_a_failed_send_does_not_stop_later_events(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One task sends every event, so if it ended the drawer would freeze."""

    class FailsOnce(_RecordingSession):
        failed = False

        async def send_custom_message(self, type: str, message: Any) -> None:
            if not self.failed:
                self.failed = True
                raise ConnectionError("the page is reconnecting")
            await super().send_custom_message(type, message)

    agent = agent_with(scripted_chat())
    store = agent._artifacts
    assert store is not None
    session = FailsOnce()
    with session_context(session):
        commons.ui.server("chat", agent)
    assert store.listener is not None

    store.listener({"type": "status", "id": "a", "status": "running"})
    store.listener({"type": "status", "id": "a", "status": "ready"})
    messages = await _drawer_messages(session, lambda m: len(m) >= 1)

    assert [m["status"] for m in messages] == ["ready"]
    assert "A document event was not shown" in caplog.text
