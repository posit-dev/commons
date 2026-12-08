"""Build test agents over a sample sales table, and collect what they stream.

The agents answer from a scripted model instead of a live one, so each test
chooses the model's responses. ``collect()`` runs one ``stream_async()`` turn
and returns every chunk the agent yields.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

import pandas as pd
from chatlas.types import Content

from commons import Commons, data_source
from commons._agent import Agent
from commons._citations import CitationRequest
from commons._execution._thread import WorkerThread
from commons._handles import HandleStore

from ._provider import scripted_chat


def frame() -> pd.DataFrame:
    return pd.DataFrame(
        {"revenue": [500.0, 900.0, 300.0], "region": ["EMEA", "Americas", "EMEA"]}
    )


def sales() -> Any:
    return data_source(sales=frame())


async def collect(agent: Agent, *args: Any, **kwargs: Any) -> list[Any]:
    return [chunk async for chunk in await agent.stream_async(*args, **kwargs)]


def agent_over(source: Any, responses: Iterable[Sequence[Content]] = ()) -> Agent:
    return new_agent(scripted_chat(responses), source)


def logging_agent_over(
    source: Any,
    responses: Iterable[Sequence[Content]] = (),
    *,
    conversation_id: str | None = None,
    **options: Any,
) -> Agent:
    """An agent with trajectory logging live.

    Needs a recording provider and message capture on, which the
    `logging_agent` fixture sets up.
    """
    client = scripted_chat(responses)
    client.conversation_id = conversation_id
    agent = new_agent(client, source, log=True, **options)
    assert agent._tracing, "trajectory logging is not live"
    return agent


def new_agent(
    client: Any,
    data_sources: Any,
    semantic_layer: Any = None,
    context_layer: Any = None,
    *,
    instructions: str | None = None,
    **options: Any,
) -> Agent:
    """An agent over a commons built from these layers."""
    commons = Commons(
        data_sources=data_sources,
        semantic_layer=semantic_layer,
        context_layer=context_layer,
        instructions=instructions,
    )
    return Agent(client, commons, **options)


def handles_of(agent: Agent) -> HandleStore:
    """The agent's handle store, which every agent but a trusted-only one has."""
    assert agent._handles is not None
    return agent._handles


def citation_request_of(agent: Agent) -> CitationRequest:
    """The agent's citation request, which a trusted-only agent does not have."""
    assert agent._citation_request is not None
    return agent._citation_request


def python_of(agent: Agent) -> WorkerThread:
    """The agent's Python session, which a trusted-only agent does not have."""
    assert agent._python is not None
    return agent._python
