"""The server side of a commons chat: what a py-shiny app wires around an agent."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import shinychat
from htmltools import Tag, div, tags
from shiny import reactive
from shiny.session import Session, require_active_session

from .._agent import Agent
from .._artifacts._store import ArtifactStore, artifact_select_event
from .._tracing import commons_span
from ._history import hide_reminders
from ._share import share_icon, share_server

__all__ = ["check_commons_client", "server"]

logger = logging.getLogger(__name__)


def server(id: str, client: Agent, **kwargs: Any) -> shinychat.Chat:
    """Wire a commons agent to the chat element `id` on the page.

    Pair this with a page built on `commons.ui.theme()`, so the chat assets
    the answers reference are served. In a deployed app, build the agent
    inside the server function and pass it here, so each session gets its
    own agent state.

    Documents written by the agent open in the chat's drawer, which
    `shinychat.page_chat()` and `shinychat.chat_ui()` include by default. A
    page with `drawer=False` does not show them, though the agent still writes
    them. They read best in a wider drawer than the default, such as
    `drawer=shinychat.chat_drawer(width=640, open=False)`.

    A `client` that is not a commons agent raises `TypeError`: a plain
    chatlas chat has none of the citation or provenance handling the chat
    surface renders.

    On Posit Connect, viewers can publish a read-only copy of a document,
    plot, or table. Sharing is available only when the app runs on Posit
    Connect. Shared items are published as the viewer who shares them, so
    only viewers whose Connect account can publish content can share. Items
    can only be shared with people who can view the app. Sharing works on a
    default Connect installation, but administrators may have turned it off.

    Parameters
    ----------
    id
        The id of the chat element on the page.
    client
        A commons agent.
    **kwargs
        Passed to `shinychat.Chat()`.
    """
    check_commons_client(client)

    with commons_span("commons_server_start", {"commons.server.id": id}):
        session = require_active_session(None)
        _prewarm_on_idle(client, session)
        chat = shinychat.Chat(id, client=client, **kwargs)
        hide_reminders(chat)
        share_input = share_server(id, client, chat, session)
        store = client._artifacts
        if store is not None:
            _artifact_drawer(id, store, chat, session, share_input)

        # shinychat owns the conversation identity; commons only needs to
        # know that a restore happened.
        @chat.history.on_restore
        def _(values: dict[str, Any]) -> None:
            client.queue_restore_reminder()
            if store is not None:
                store.restore(values.get("commons_artifacts") or {})

        if store is not None:

            @chat.history.on_save
            def _(values: dict[str, Any]) -> None:
                values["commons_artifacts"] = store.values()

    return chat


def _artifact_drawer(
    id: str,
    store: ArtifactStore,
    chat: shinychat.Chat,
    session: Session,
    share_input: str | None = None,
) -> None:
    """Show the agent's documents in the chat's drawer.

    The drawer is filled once with a `<commons-artifact-view>`, because every
    drawer update replaces its content wholesale; streaming and renders
    reach the view as custom messages instead.
    """
    view = session.ns(id)
    open_input = f"{id}_artifact_open"
    store.link_input = session.ns(open_input)
    store.link_view = view
    mounted = False
    # The document on view, whose title the drawer has.
    on_view: str | None = None
    # A document's session answers on its own thread, and the view needs its
    # events in the order they happened, so one task sends them all.
    events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def show(title: str) -> None:
        nonlocal mounted
        if mounted:
            await chat.drawer.show(title=title)
        else:
            await chat.drawer.show(
                content=artifact_view_ui(view, share_input), title=title
            )
            mounted = True

    async def deliver(event: dict[str, Any]) -> None:
        nonlocal on_view
        kind, document = event.get("type"), event.get("id")
        title = str(event.get("title") or document)
        if kind in ("open", "version", "select"):
            on_view = document
            await show(title)
        elif kind == "refresh" and document == on_view:
            # The dropped rewrite may have had another title. An update leaves
            # a drawer the user has closed as it is.
            await chat.drawer.update(title=title)
        elif kind == "reset":
            on_view = None
            if mounted:
                await chat.drawer.hide()
        message: dict[str, object] = {"view": view}
        message.update({k: v for k, v in event.items() if v is not None})
        await session.send_custom_message("commons-artifact", message)

    async def send_events() -> None:
        while True:
            event = await events.get()
            try:
                await deliver(event)
            except Exception:
                logger.warning("A document event was not shown", exc_info=True)

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # Only a server function called outside an app has no loop, and it
        # has no page to show documents on.
        return
    sender = loop.create_task(send_events())

    def listener(event: dict[str, Any]) -> None:
        if not loop.is_closed():
            loop.call_soon_threadsafe(events.put_nowait, event)

    def stop_sending() -> None:
        sender.cancel()
        # An agent shared across sessions may have moved on to a newer one.
        if store.listener is listener:
            store.listener = None

    session.on_ended(stop_sending)
    store.listener = listener

    @reactive.effect
    @reactive.event(session.input[open_input])
    def _() -> None:
        request = session.input[open_input]()
        artifact = store.get(
            request.get("artifact") if isinstance(request, dict) else None
        )
        if artifact is None:
            return
        streaming = store.streaming_run(artifact.id)
        events.put_nowait(artifact_select_event(artifact, streaming))


def artifact_view_ui(view: str, share_input: str | None = None) -> Tag:
    """The drawer's document view, which `commons-artifact.js` fills.

    With a `share_input`, the view has a share button the script shows for a
    finished document once the page can share.
    """
    share = None
    if share_input is not None:
        share = tags.button(
            share_icon(),
            "Share",
            type="button",
            class_="btn btn-sm btn-outline-secondary commons-artifact-share",
            hidden=True,
        )
    return Tag(
        "commons-artifact-view",
        div(
            div(class_="commons-artifact-status", role="status"),
            share,
            class_="commons-artifact-actions",
        ),
        div(class_="commons-artifact-notice", role="alert"),
        div(class_="commons-artifact-body"),
        view=view,
        share_input=share_input,
    )


def check_commons_client(client: Agent) -> None:
    """Raise `TypeError` unless `client` is a commons agent."""
    if not isinstance(client, Agent):
        raise TypeError(
            "client must be a commons Agent, e.g. from commons.Agent(), "
            f"not {type(client).__name__}."
        )


def _prewarm_on_idle(client: Agent, session: Session) -> None:
    """Warm the agent's caches once the app has served its first page."""

    def prewarm() -> None:
        try:
            client.prewarm()
        except Exception as err:  # any failure must warn, not abort
            # A cold cache only costs the first question some time, and an
            # error escaping the callback would take the app down. Log rather
            # than warn: the warnings module shows an identical message only
            # once per process, which would hide a failure that recurs every
            # session.
            logger.warning("prewarm failed: %s", err, exc_info=True)

    session.on_flushed(prewarm, once=True)
