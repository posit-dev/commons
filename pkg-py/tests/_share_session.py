"""A shiny session driven the way a browser drives it, for the share dialog.

``ShareSession`` runs shiny's own session over a fake websocket: a test sends
the inputs a page would, waits for the work they start to settle, and reads
the dialogs, inserted UI, and output values the server sent back. The
request carries a Connect session token, as Connect's proxy adds one.

``share_chat()`` is a conversation whose one ``run_sql`` table can be shared,
with a fake of the chat's history hooks that counts saves.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import pandas as pd
from chatlas import AssistantTurn, UserTurn
from chatlas.types import ContentText, ContentToolRequest, ContentToolResult
from shiny import App, reactive, ui
from shiny._connection import MockConnection
from shiny.reactive._core import _reactive_environment
from shiny.session import Session
from starlette.requests import HTTPConnection

import commons
from commons._agent import Agent
from commons._tools import ToolContext, build_commons_tools
from tests._agents import new_agent
from tests._provider import scripted_chat


class _Connection(MockConnection):
    def __init__(self, token: str | None) -> None:
        super().__init__()
        headers = []
        if token is not None:
            headers.append((b"posit-connect-user-session-token", token.encode()))
        # A whole scope, since shiny reads the URL when tracing is on.
        self._http_conn = HTTPConnection(
            scope={
                "type": "websocket",
                "scheme": "ws",
                "server": ("localhost", 8000),
                "path": "/websocket/",
                "root_path": "",
                "query_string": b"",
                "headers": headers,
            }
        )
        self.sent: list[dict[str, Any]] = []

    async def send(self, message: str) -> None:
        self.sent.append(json.loads(message))


class ShareSession:
    """One browser session of an app whose server is ``server``."""

    def __init__(
        self, server: Callable[[Session], Any], token: str | None = "session-token"
    ) -> None:
        def app_server(input: Any, output: Any, session: Session) -> None:
            server(session)

        self.conn = _Connection(token)
        self.session = App(ui.page_fluid(), app_server)._create_session(self.conn)
        self._run: asyncio.Task[None] | None = None

    async def start(self, **inputs: Any) -> None:
        # shiny's reactive lock belongs to the loop it was made on, and each
        # test runs on a loop of its own.
        _reactive_environment._lock = None
        self._run = asyncio.create_task(self.session._run())
        self.conn.cause_receive(json.dumps({"method": "init", "data": inputs}))
        await self.settle()

    async def set_inputs(self, **inputs: Any) -> None:
        self.conn.cause_receive(json.dumps({"method": "update", "data": inputs}))
        await self.settle()

    async def settle(self) -> None:
        """Wait until the inputs are handled and the work they started is done."""
        quiet = 0
        for _ in range(2000):
            await asyncio.sleep(0.005)
            busy = [
                task
                for task in asyncio.all_tasks()
                if task is not asyncio.current_task()
                and task is not self._run
                and not task.done()
                # The chat's drawer keeps a task waiting for document events.
                and getattr(task.get_coro(), "__qualname__", None)
                != "_artifact_drawer.<locals>.send_events"
            ]
            idle = (
                not busy and self.conn._queue.empty() and not reactive.lock().locked()
            )
            quiet = quiet + 1 if idle else 0
            if quiet >= 3:
                return
        raise AssertionError("the session is still busy")

    async def close(self) -> None:
        self.conn.cause_disconnect()
        if self._run is not None:
            await self._run

    def messages(self, kind: str) -> list[Any]:
        return [message[kind] for message in self.conn.sent if kind in message]

    @property
    def modals(self) -> list[str]:
        """The HTML of each dialog shown, in order."""
        return [
            modal["message"]["html"]
            for modal in self.messages("modal")
            if modal.get("type") == "show"
        ]

    @property
    def inserts(self) -> list[tuple[str, str]]:
        return [
            (insert["selector"], insert["content"]["html"])
            for insert in self.messages("shiny-insert-ui")
        ]

    @property
    def removes(self) -> list[str]:
        return [remove["selector"] for remove in self.messages("shiny-remove-ui")]

    def output(self, id: str) -> str | None:
        """The HTML output ``id`` last showed, or None when it shows nothing."""
        latest: Any = None
        for values in self.messages("values"):
            if id in values:
                latest = values[id]
        return latest["html"] if isinstance(latest, dict) else None

    def input_messages(self, id: str) -> list[dict[str, Any]]:
        return [
            message["message"]
            for batch in self.messages("inputMessages")
            for message in batch
            if message["id"] == id
        ]


@dataclass
class FakeHistory:
    """The history hooks the share dialog uses, with the saves counted."""

    conversation: reactive.Value[str | None] = field(
        default_factory=lambda: reactive.value[str | None]("conversation")
    )
    saves: int = 0
    save_callbacks: list[Callable[[dict[str, Any]], None]] = field(default_factory=list)
    restore_callbacks: list[Callable[[dict[str, Any]], None]] = field(
        default_factory=list
    )

    def conversation_id(self) -> str | None:
        return self.conversation()

    def on_save(self, fn: Callable[[dict[str, Any]], None]) -> Any:
        self.save_callbacks.append(fn)
        return fn

    def on_restore(self, fn: Callable[[dict[str, Any]], None]) -> Any:
        self.restore_callbacks.append(fn)
        return fn

    async def save(self) -> bool:
        self.saves += 1
        return True

    def values(self) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for fn in self.save_callbacks:
            fn(values)
        return values

    def restore(self, values: dict[str, Any]) -> None:
        for fn in self.restore_callbacks:
            fn(values)


@dataclass
class _Stream:
    state: reactive.Value[str] = field(
        default_factory=lambda: reactive.value("initial")
    )

    def status(self) -> str:
        return self.state()


@dataclass
class FakeChat:
    """What the share dialog reads of a shinychat chat."""

    history: FakeHistory = field(default_factory=FakeHistory)
    latest_message_stream: _Stream = field(default_factory=_Stream)


@dataclass
class ShareChat:
    agent: Agent
    chat: FakeChat
    output_id: str

    def receipt(self, key: str | None = None) -> dict[str, Any] | None:
        key = key or f"output:{self.output_id}"
        return self.chat.history.values()["commons_shares"].get(key)

    def server(self, session: Session) -> str | None:
        from commons._ui._share import share_server

        return share_server("chat", self.agent, self.chat, session)


def share_chat() -> ShareChat:
    """A conversation whose one ``run_sql`` table can be shared."""
    source = commons.data_source(sales=pd.DataFrame({"region": ["EMEA", "APAC"]}))
    agent = new_agent(scripted_chat(), source)
    tools = build_commons_tools(ToolContext(sources={"db": source}))
    run_sql = next(tool for tool in tools if tool.name == "run_sql")
    request = ContentToolRequest(
        id="q1", name="run_sql", arguments={"sql": "SELECT region FROM sales"}
    )
    result = run_sql.func(sql="SELECT region FROM sales")
    assert isinstance(result, ContentToolResult)
    result.request = request
    agent.set_turns(
        [
            UserTurn([ContentText(text="Which regions?")]),
            AssistantTurn([request]),
            UserTurn([result]),
        ]
    )
    markdown = result.extra["display"]["markdown"]
    output_id = markdown.split('data-commons-share="', 1)[1][:16]
    return ShareChat(agent=agent, chat=FakeChat(), output_id=output_id)
