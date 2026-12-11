"""An agent built with mode="trusted only" answers only with trusted calculations.

It has no SQL or Python fallback, so nothing it offers or says may point the
model at one, and its answers carry no provenance marker. Which tools each
composition registers, and how describe_table and search_pool describe
themselves, are pinned for both packages in tests/shared/tool-registration.json.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import pandas as pd
import pytest
from chatlas import ContentToolRequest, ContentToolResult, Tool
from pydantic import Field

from commons import Agent, Commons, data_source, measure, semantic_layer
from commons._definitions import build_registry
from commons._handles import HandleStore
from commons._pool import run_metrics, search_pool_text, trusted_usage
from commons._reminders import RESTORED_CONVERSATION_REMINDER
from commons._tools import ToolContext

from ._agents import collect
from ._provider import scripted_chat, text

TABLE = """
name: retail sales
description: Order and revenue data for a small retailer.
tables:
  - name: sales
    description: One row per order line.
    columns:
      - name: revenue
        type: number(quantity)
      - name: region
        type: enum
        values: [Americas, APAC, EMEA]
    definitions:
"""

DEFINITIONS = """
      - name: emea
        description: EMEA rows only.
        expr: region = 'EMEA'
      - name: total_revenue
        description: Revenue over every order line.
        expr: SUM(revenue)
"""

MIXED_GRAIN = """
      - name: total_revenue
        expr: SUM(revenue)
      - name: above_minimum
        expr: revenue > MIN(revenue)
"""


def sales() -> pd.DataFrame:
    return pd.DataFrame(
        {"revenue": [500.0, 900.0, 300.0], "region": ["EMEA", "Americas", "EMEA"]}
    )


@measure(description="Count orders, optionally in one region.")
def order_count(
    region: Annotated[str | None, Field(description="A region.")] = None,
) -> int:
    rows = sales()
    return len(rows if region is None else rows[rows["region"] == region])


def documented(tmp_path: Path, definitions: str = DEFINITIONS) -> Any:
    path = tmp_path / "data-dict.yaml"
    path.write_text(TABLE + definitions, encoding="utf-8")
    return data_source(sales=sales(), dictionary=path)


def trusted(**layers: Any) -> Agent:
    layers.setdefault("data_sources", data_source(sales=sales()))
    options = {
        key: layers.pop(key) for key in ("network", "responses") if key in layers
    }
    return Agent(
        scripted_chat(options.pop("responses", ())),
        Commons(**layers),
        mode="trusted only",
        **options,
    )


def tool(agent: Agent, name: str) -> Tool:
    found = next(tool for tool in agent.get_tools() if tool.name == name)
    assert isinstance(found, Tool)
    return found


def body(agent: Agent, tool_name: str, **arguments: Any) -> str:
    result = tool(agent, tool_name).func(**arguments)
    assert isinstance(result, ContentToolResult)
    assert isinstance(result.value, str)
    return result.value


def test_a_trusted_only_agent_registers_no_fallback_tools(tmp_path: Path) -> None:
    agent = trusted(semantic_layer=semantic_layer(order_count))

    assert [tool.name for tool in agent.get_tools()] == [
        "search_pool",
        "call_measure",
        "search_context",
        "describe_table",
        "load_skill",
    ]
    assert agent._python is None
    assert agent._handles is None
    assert agent._citation_request is None

    metrics = trusted(data_sources={"sales_db": documented(tmp_path)})
    assert [tool.name for tool in metrics.get_tools()] == [
        "call_metrics",
        "search_context",
        "describe_table",
        "load_skill",
    ]


def test_a_trusted_only_agent_needs_a_trusted_calculation(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="needs at least one trusted calculation"):
        trusted()
    # A filter alone has no trusted path.
    filters_only = "      - name: emea\n        expr: region = 'EMEA'\n"
    with pytest.raises(ValueError, match="needs at least one trusted calculation"):
        trusted(data_sources={"sales_db": documented(tmp_path, filters_only)})


def test_a_trusted_only_agent_has_no_python_session_to_open() -> None:
    with pytest.raises(ValueError, match='network="full" can\'t be combined'):
        trusted(semantic_layer=semantic_layer(order_count), network="full")


def test_network_is_validated_without_a_python_session() -> None:
    with pytest.raises(ValueError, match="network must be one of"):
        trusted(semantic_layer=semantic_layer(order_count), network="some")


def test_mode_is_validated() -> None:
    with pytest.raises(ValueError, match="mode must be one of"):
        Agent(
            scripted_chat(),
            Commons(data_sources=data_source(sales=sales())),
            mode="strict",  # type: ignore[arg-type]
        )


def test_the_prompt_drops_the_fallback_path_and_citations() -> None:
    prompt = trusted(semantic_layer=semantic_layer(order_count)).system_prompt or ""

    assert "Answer data questions only with trusted calculations" in prompt
    assert "## Citations" not in prompt
    assert "citation>" not in prompt
    assert "run_sql" not in prompt
    assert "run_python" not in prompt


def test_describe_table_frames_definitions_for_trusted_calculations(
    tmp_path: Path,
) -> None:
    agent = trusted(data_sources={"sales_db": documented(tmp_path)})

    described = body(agent, "describe_table", table="sales")

    assert "revenue" in described
    assert "compute metrics with call_metrics" in described
    assert "tokens in SQL" not in described


def test_trusted_results_have_no_handle_for_python() -> None:
    agent = trusted(semantic_layer=semantic_layer(order_count))

    result = body(agent, "call_measure", name="order_count", arguments="{}")

    assert "Available to" not in result


def test_a_trusted_only_context_has_no_handle_store() -> None:
    """Results would otherwise offer a `run_python` handle the agent cannot use."""
    sources = {"sales_db": data_source(sales=sales())}

    assert ToolContext(sources=sources, trusted_only=True).handles is None
    assert ToolContext(sources=sources).handles is not None
    with pytest.raises(ValueError, match="no handle store"):
        ToolContext(sources=sources, trusted_only=True, handles=HandleStore())


def test_search_pool_points_definitions_at_call_metrics_alone(
    tmp_path: Path,
) -> None:
    agent = trusted(
        data_sources={"sales_db": documented(tmp_path)},
        semantic_layer=semantic_layer(order_count),
    )

    for query in ("EMEA revenue", "total revenue", "nothing like this"):
        found = body(agent, "search_pool", query=query)
        assert "run_sql" not in found and "SQL query" not in found, query


def test_search_pool_shows_when_no_trusted_calculation_can_use_a_definition(
    tmp_path: Path,
) -> None:
    """The shared guidance reaches the search result, with the table's metrics found."""
    source = documented(tmp_path, MIXED_GRAIN)
    records = build_registry({"sales_db": source}).records
    above = next(record for record in records if record.name == "above_minimum")
    registry = build_registry({"sales_db": source})

    found = search_pool_text({}, registry, "above minimum", trusted_only=True)

    assert trusted_usage(above, True, False) in found
    assert "run_sql" not in found


@pytest.mark.parametrize("argument", ["dimensions", "filters"])
def test_call_metrics_errors_do_not_point_at_fallback_tools(
    tmp_path: Path, argument: str
) -> None:
    source = documented(tmp_path, MIXED_GRAIN)
    registry = build_registry({"sales_db": source})

    with pytest.raises(ValueError, match="no other trusted calculation") as raised:
        run_metrics(
            registry,
            source,
            "sales_db",
            ["total_revenue"],
            dimensions=["above_minimum"] if argument == "dimensions" else None,
            filters=["above_minimum"] if argument == "filters" else None,
            trusted_only=True,
        )
    assert "run_sql" not in str(raised.value)


async def test_an_answer_has_no_provenance_marker() -> None:
    """A measure-backed answer would show the Trusted marker on a normal agent."""
    request = ContentToolRequest(
        id="call-1",
        name="call_measure",
        arguments={"name": "order_count", "arguments": "{}"},
    )
    responses = [[request], text("Three orders.")]
    normal = Agent(
        scripted_chat(responses),
        Commons(
            data_sources=data_source(sales=sales()),
            semantic_layer=semantic_layer(order_count),
        ),
    )
    agent = trusted(semantic_layer=semantic_layer(order_count), responses=responses)

    assert any("<shiny-aside" in str(chunk) for chunk in await collect(normal, "Q"))
    assert not any("<shiny-aside" in str(chunk) for chunk in await collect(agent, "Q"))


async def test_a_restored_conversation_gets_no_python_reminder() -> None:
    agent = trusted(
        semantic_layer=semantic_layer(order_count), responses=[text("Hello.")]
    )
    agent.queue_restore_reminder()

    await collect(agent, "Q")

    sent = str(agent.get_turns()[0].contents)
    assert RESTORED_CONVERSATION_REMINDER not in sent
