"""Test the span a logging agent opens around each turn.

A trace reader uses this span to find the spans of one turn and the asker, the
Connect user GUID. These tests check that chatlas's spans nest under it in both
``chat()`` and ``stream_async()``, that it records the GUID of the session
token on the chat path and of the A2A request on the A2A path and never a
username, and that concurrent conversations do not share it. They also check
that a stream ends the span however the stream stops, and never leaves it
current between chunks, where another context could detach it.
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import gc
import json
import logging
import sys
import types
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from chatlas import Chat
from chatlas.types import Content
from opentelemetry import trace

from commons._agent import Agent
from commons._tracing import TURN_SPAN, USER_ATTRIBUTE, trajectory_user
from tests._agents import new_agent

from ._agents import agent_over, collect, logging_agent_over, sales
from ._provider import ScriptedProvider, text
from ._shared import load_shared_fixture

TURN = load_shared_fixture("traces")["conversation_turn"]


@pytest.fixture
def source() -> Any:
    return sales()


def test_the_names_match_the_shared_contract() -> None:
    assert TURN_SPAN == TURN["span"]
    assert USER_ATTRIBUTE == TURN["user_attribute"]


def test_the_shared_user_cases_are_present() -> None:
    assert TURN["user_cases"]


SESSION_TOKEN_HEADER = "posit-connect-user-session-token"
A2A_MODULE = "posit.connect.external.a2a"
GUID = "7f3c2a10-5b8e-4d21-9c43-0a1b2c3d4e5f"
OTHER_GUID = "0b9d1e52-77c4-4a0e-8f1d-2c5a6b7d8e90"


def session_with(token: str | None, **fields: Any) -> Any:
    """A session object that carries the headers of its request, as Shiny's does."""
    headers = {} if token is None else {SESSION_TOKEN_HEADER: token}
    return SimpleNamespace(http_conn=SimpleNamespace(headers=headers), **fields)


def token_for(guid: str) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"sub": guid}).encode())
    return f"header.{payload.rstrip(b'=').decode()}.signature"


def session_for(case: dict[str, Any]) -> Any:
    if case.get("session") is False:
        return None
    user = case.get("session_user")
    if not case.get("module"):
        if "token" not in case:
            return SimpleNamespace(user=user)
        return session_with(case["token"], user=user)
    pytest.importorskip("shiny")
    from ._session import IdleSession

    root = IdleSession()
    root.user = user
    root.http_conn = SimpleNamespace(headers={SESSION_TOKEN_HEADER: case["token"]})
    return root.make_scope("module")


@pytest.mark.parametrize("case", TURN["user_cases"], ids=lambda c: c["name"])
def test_the_asker_is_the_guid_in_the_session_token(case: Any) -> None:
    assert trajectory_user(session_for(case)) == case["recorded"]


def test_the_shared_cases_cover_a_recorded_guid_and_a_refused_username() -> None:
    recorded = {c["recorded"] for c in TURN["user_cases"]}
    assert recorded == {None, GUID}
    assert any(c.get("session_user") and "token" not in c for c in TURN["user_cases"])


def test_a_module_scope_of_the_current_session_has_its_guid() -> None:
    pytest.importorskip("shiny")
    from shiny.session import session_context

    from ._session import IdleSession

    root = IdleSession()
    root.http_conn = SimpleNamespace(headers={SESSION_TOKEN_HEADER: token_for(GUID)})
    with session_context(root.make_scope("module")):
        assert trajectory_user() == GUID


def test_outside_a_session_there_is_no_user() -> None:
    assert trajectory_user() is None


def test_a_session_without_request_headers_has_no_user() -> None:
    assert trajectory_user(SimpleNamespace(user="alice")) is None
    assert trajectory_user(SimpleNamespace(http_conn=None)) is None
    assert trajectory_user(SimpleNamespace(http_conn=SimpleNamespace())) is None


def test_a_session_whose_headers_lack_the_token_has_no_user() -> None:
    assert trajectory_user(session_with(None, user="alice")) is None


def test_the_header_name_is_matched_without_regard_to_case() -> None:
    pytest.importorskip("starlette")
    from starlette.datastructures import Headers

    headers = Headers({"Posit-Connect-User-Session-Token": token_for(GUID)})
    session = SimpleNamespace(http_conn=SimpleNamespace(headers=headers))
    assert trajectory_user(session) == GUID


def test_two_token_headers_are_no_user() -> None:
    # Connect sets one header and overwrites any copy a client sends, so a
    # second value means the request did not come through Connect.
    pytest.importorskip("starlette")
    from starlette.datastructures import Headers

    name = SESSION_TOKEN_HEADER.encode()
    both = Headers(
        raw=[(name, token_for(GUID).encode()), (name, token_for(OTHER_GUID).encode())]
    )
    assert (
        trajectory_user(SimpleNamespace(http_conn=SimpleNamespace(headers=both)))
        is None
    )
    one = Headers(raw=[(name, token_for(GUID).encode())])
    assert (
        trajectory_user(SimpleNamespace(http_conn=SimpleNamespace(headers=one))) == GUID
    )


def test_another_header_is_not_the_token() -> None:
    other = SimpleNamespace(
        http_conn=SimpleNamespace(
            headers={"posit-connect-user-session": token_for(GUID)}
        )
    )
    assert trajectory_user(other) is None


def test_a_token_that_is_not_a_string_is_no_user() -> None:
    assert trajectory_user(session_with(1234)) is None  # type: ignore[arg-type]


# ---- the asker on the A2A path ---------------------------------------------


def fake_a2a(monkeypatch: pytest.MonkeyPatch, current_request: Any) -> None:
    module = types.ModuleType(A2A_MODULE)
    module.current_request = current_request  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, A2A_MODULE, module)


def request_of(guid: Any) -> Any:
    return SimpleNamespace(visitor_guid=guid)


def test_the_a2a_request_gives_the_asker(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_a2a(monkeypatch, lambda: request_of(GUID))
    assert trajectory_user() == GUID


def test_the_a2a_request_comes_before_the_session_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_a2a(monkeypatch, lambda: request_of(GUID))
    assert trajectory_user(session_with(token_for(OTHER_GUID))) == GUID


def test_outside_an_a2a_turn_the_session_token_is_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_a2a(monkeypatch, lambda: None)
    assert trajectory_user(session_with(token_for(GUID))) == GUID
    assert trajectory_user(session_with(None)) is None


@pytest.mark.parametrize("guid", ["", None, 7, ["a"]], ids=repr)
def test_an_a2a_request_without_a_usable_guid_falls_to_the_session(
    monkeypatch: pytest.MonkeyPatch, guid: Any
) -> None:
    fake_a2a(monkeypatch, lambda: request_of(guid))
    assert trajectory_user(session_with(token_for(OTHER_GUID))) == OTHER_GUID
    assert trajectory_user(session_with(None)) is None


def test_an_a2a_request_without_a_visitor_falls_to_the_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_a2a(monkeypatch, lambda: SimpleNamespace())
    assert trajectory_user(session_with(token_for(OTHER_GUID))) == OTHER_GUID


def test_an_a2a_module_without_current_request_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, A2A_MODULE, types.ModuleType(A2A_MODULE))
    assert trajectory_user() is None
    assert trajectory_user(session_with(token_for(GUID))) == GUID


def test_a_current_request_that_is_not_callable_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_a2a(monkeypatch, request_of(GUID))
    assert trajectory_user() is None


def test_the_a2a_module_is_never_imported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    package = tmp_path
    for name in ("posit", "connect", "external"):
        package = package / name
        package.mkdir()
        (package / "__init__.py").write_text("")
    (package / "a2a.py").write_text(
        "from types import SimpleNamespace\n"
        f"def current_request():\n    return SimpleNamespace(visitor_guid={GUID!r})\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in [m for m in sys.modules if m == "posit" or m.startswith("posit.")]:
        monkeypatch.delitem(sys.modules, name)
    assert trajectory_user() is None
    assert trajectory_user(session_with(None)) is None
    assert A2A_MODULE not in sys.modules


# ---- the span around a turn ------------------------------------------------


def context_errors(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name.startswith("opentelemetry.context")]


async def test_a_turns_chat_spans_descend_from_the_turn_span(
    logging_agent: Agent, spans: Any
) -> None:
    await collect(logging_agent, "one")
    (turn,) = spans(TURN["span"])
    (invoke,) = spans("invoke_agent")
    assert turn.parent is None
    assert invoke.parent.span_id == turn.context.span_id
    assert dict(turn.attributes) == {}


async def test_each_turn_is_its_own_trace(logging_agent: Agent, spans: Any) -> None:
    await collect(logging_agent, "one")
    await collect(logging_agent, "two")
    assert len({s.context.trace_id for s in spans(TURN["span"])}) == 2


def test_a_synchronous_chat_is_a_turn_too(logging_agent: Agent, spans: Any) -> None:
    logging_agent.chat("one", echo="none")
    (turn,) = spans(TURN["span"])
    (invoke,) = spans("invoke_agent")
    assert invoke.parent.span_id == turn.context.span_id


async def test_an_agent_that_does_not_log_opens_no_turn_span(
    source: Any, spans: Any
) -> None:
    await collect(agent_over(source), "one")
    assert spans(TURN["span"]) == []


async def test_three_concurrent_conversations_stay_apart(
    source: Any, logging_live: Any
) -> None:
    agents = [logging_agent_over(source, conversation_id=f"c{i}") for i in range(3)]

    async def talk(agent: Agent) -> None:
        for prompt in ("one", "two"):
            async for _ in await agent.stream_async(prompt):
                await asyncio.sleep(0)  # let the other conversations run

    await asyncio.gather(*(talk(agent) for agent in agents))
    turn_traces = {s.context.trace_id for s in logging_live(TURN["span"])}
    by_conversation: dict[str, set[int]] = {}
    for span in logging_live("invoke_agent"):
        assert span.context.trace_id in turn_traces
        conversation = span.attributes[TURN["conversation_attribute"]]
        by_conversation.setdefault(conversation, set()).add(span.context.trace_id)
    assert set(by_conversation) == {agent.conversation_id for agent in agents}
    assert all(len(traces) == 2 for traces in by_conversation.values())
    assert sum(len(t) for t in by_conversation.values()) == len(turn_traces) == 6


async def test_walking_away_early_still_ends_the_turn_span(
    source: Any, logging_live: Any, caplog: pytest.LogCaptureFixture
) -> None:
    agent = logging_agent_over(source, [text("First. ", "Second.")])
    stream = await agent.stream_async("one")
    await anext(stream)
    await stream.aclose()
    assert len(logging_live(TURN["span"])) == 1
    assert context_errors(caplog) == []


async def test_the_turn_span_is_not_current_between_chunks(
    source: Any, logging_live: Any
) -> None:
    agent = logging_agent_over(source, [text("First. ", "Second.")])
    stream = await agent.stream_async("one")
    await anext(stream)
    assert not trace.get_current_span().get_span_context().is_valid
    await stream.aclose()


async def test_a_stream_dropped_without_closing_still_ends_the_turn_span(
    source: Any, logging_live: Any, caplog: pytest.LogCaptureFixture
) -> None:
    agent = logging_agent_over(source, [text("First. ", "Second.")])
    stream = await agent.stream_async("one")
    await anext(stream)
    # The event loop closes an abandoned generator from a task of its own.
    del stream
    gc.collect()
    for _ in range(5):
        await asyncio.sleep(0)
    assert len(logging_live(TURN["span"])) == 1
    assert context_errors(caplog) == []


class ProviderDown(Exception):
    pass


class DroppingProvider(ScriptedProvider):
    """Stream the first chunk of each response, then fail."""

    async def chat_perform_async(self, **kwargs: Any) -> AsyncIterator[Content]:  # type: ignore[override]
        chunks = await super().chat_perform_async(**kwargs)

        async def dropping() -> AsyncIterator[Content]:
            async for chunk in chunks:
                yield chunk
                raise ProviderDown("the connection dropped")

        return dropping()


async def test_a_provider_error_partway_still_ends_the_turn_span(
    source: Any, logging_live: Any, caplog: pytest.LogCaptureFixture
) -> None:
    client = Chat(provider=DroppingProvider([text("First. ", "Second.")]))
    agent = new_agent(client, source, log=True)
    assert agent._tracing
    with pytest.raises(ProviderDown):
        await collect(agent, "one")
    assert len(logging_live(TURN["span"])) == 1
    assert context_errors(caplog) == []


async def test_the_session_guid_is_recorded_when_the_turn_starts(
    logging_agent: Agent, spans: Any
) -> None:
    pytest.importorskip("shiny")
    from shiny.session import session_context

    from ._session import IdleSession

    session = IdleSession()
    session.user = "alice"
    session.http_conn = SimpleNamespace(headers={SESSION_TOKEN_HEADER: token_for(GUID)})
    with session_context(session):
        stream = await logging_agent.stream_async("one")
    async for _ in stream:  # pulled outside the session, as a chat UI does
        pass
    (turn,) = spans(TURN["span"])
    assert turn.attributes[TURN["user_attribute"]] == GUID


def test_a_synchronous_chat_records_the_session_guid(
    logging_agent: Agent, spans: Any
) -> None:
    pytest.importorskip("shiny")
    from shiny.session import session_context

    from ._session import IdleSession

    session = IdleSession()
    session.user = "alice"
    session.http_conn = SimpleNamespace(headers={SESSION_TOKEN_HEADER: token_for(GUID)})
    with session_context(session):
        logging_agent.chat("one", echo="none")
    (turn,) = spans(TURN["span"])
    assert turn.attributes[TURN["user_attribute"]] == GUID


def test_a_session_with_only_a_username_records_no_asker(
    logging_agent: Agent, spans: Any
) -> None:
    pytest.importorskip("shiny")
    from shiny.session import session_context

    from ._session import IdleSession

    session = IdleSession()
    session.user = "alice"
    with session_context(session):
        logging_agent.chat("one", echo="none")
    (turn,) = spans(TURN["span"])
    assert TURN["user_attribute"] not in turn.attributes


async def test_an_a2a_turn_records_the_visitor_guid_when_the_turn_starts(
    logging_agent: Agent, spans: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = contextvars.ContextVar[Any]("fake_a2a_request", default=None)
    fake_a2a(monkeypatch, current.get)
    marker = current.set(request_of(GUID))
    try:
        stream = await logging_agent.stream_async("one")
    finally:
        current.reset(marker)
    async for _ in stream:  # pulled after the request scope ended
        pass
    (turn,) = spans(TURN["span"])
    assert turn.attributes[TURN["user_attribute"]] == GUID


async def test_a_turn_outside_an_a2a_request_records_no_asker(
    logging_agent: Agent, spans: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_a2a(monkeypatch, lambda: None)
    await collect(logging_agent, "one")
    (turn,) = spans(TURN["span"])
    assert dict(turn.attributes) == {}
