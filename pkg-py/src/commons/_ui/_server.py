"""The server side of a commons chat: what a py-shiny app wires around an agent."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import shinychat
from htmltools import Tag, div
from shiny import reactive
from shiny.session import Session, require_active_session

from .._agent import Agent
from .._artifacts._knit import ArtifactRun
from .._artifacts._store import Artifact, ArtifactStore, write_failure_notice
from .._tracing import commons_span
from ._history import hide_reminders

__all__ = ["check_commons_client", "server"]

logger = logging.getLogger(__name__)


def server(id: str, client: Agent, **kwargs: Any) -> shinychat.Chat:
    """Wire a commons agent to the chat element `id` on the page.

    Pair this with a page built on `commons.ui.theme()`, so the chat assets
    the answers reference are served, and give the page a drawer, such as
    `shinychat.chat_drawer(width=640, open=False)`: the documents the agent
    writes open there. In a deployed app, build the agent
    inside the server function and pass it here, so each session gets its
    own agent state.

    A `client` that is not a commons agent raises `TypeError`: a plain
    chatlas chat has none of the citation or provenance handling the chat
    surface renders.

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
        store = client._artifacts
        if store is not None:
            _artifact_drawer(id, store, chat, session)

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
    id: str, store: ArtifactStore, chat: shinychat.Chat, session: Session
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
    # A document's session answers on its own thread, and the view needs its
    # events in the order they happened, so one task sends them all.
    events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def show(title: str) -> None:
        nonlocal mounted
        if mounted:
            await chat.drawer.show(title=title)
        else:
            await chat.drawer.show(content=artifact_view_ui(view), title=title)
            mounted = True

    async def deliver(event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind in ("open", "version"):
            await show(str(event.get("title") or event.get("id")))
        elif kind == "reset" and mounted:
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

    def stop_sending() -> None:
        sender.cancel()

    session.on_ended(stop_sending)

    def listener(event: dict[str, Any]) -> None:
        if not loop.is_closed():
            loop.call_soon_threadsafe(events.put_nowait, event)

    store.listener = listener

    @reactive.effect
    @reactive.event(session.input[open_input])
    async def _() -> None:
        request = session.input[open_input]()
        artifact = store.get(
            request.get("artifact") if isinstance(request, dict) else None
        )
        if artifact is None:
            return
        await show(artifact.title)
        streaming = store.streaming_run(artifact.id)
        events.put_nowait(artifact_select_event(artifact, streaming))


def artifact_view_ui(view: str) -> Tag:
    """The drawer's document view, which `commons-artifact.js` fills."""
    return Tag(
        "commons-artifact-view",
        div(
            div(class_="commons-artifact-status", role="status"),
            class_="commons-artifact-actions",
        ),
        div(class_="commons-artifact-notice", role="alert"),
        div(class_="commons-artifact-body"),
        view=view,
    )


def artifact_select_event(
    artifact: Artifact, streaming: ArtifactRun | None = None
) -> dict[str, Any]:
    """Everything the view needs to show ``artifact`` from scratch.

    ``streaming`` is the run of a version still being written, which is what
    the view shows while it exists. Empty strings rather than None, which the
    view would read as set.
    """
    failure = artifact.errors[0] if artifact.errors and not artifact.html else ""
    if not failure and artifact.write_error:
        failure = write_failure_notice(artifact.write_error)
    status = artifact.status
    # A version on its way has sent only the pieces that changed, so the view
    # needs all of them from its run rather than the last version's.
    if streaming is not None:
        pieces, status, failure = streaming.html(), "writing", ""
    elif (
        artifact.status != "ready"
        and artifact.run is not None
        and not artifact.run.cancelled
    ):
        pieces = artifact.run.html()
    else:
        pieces = artifact.html
    return {
        "type": "select",
        "id": artifact.id,
        "title": artifact.title,
        "pieces": [{"index": i, "html": h} for i, h in enumerate(pieces)],
        "count": len(pieces),
        "status": status,
        "error": failure,
        "thumbnail": artifact.thumbnail or "",
    }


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
