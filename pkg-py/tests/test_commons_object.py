"""The Commons object, used from code without a model.

A person or a script runs the same measures, governed metrics, and queries an
agent would, and gets the same rows back. These tests run each method over a
real DuckDB source, so a method that drifts from the agent's tools fails here.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import pandas as pd
import pyarrow as pa
import pytest
from chatlas import ContentToolResult
from pydantic import Field

from commons import (
    Agent,
    Commons,
    context_layer,
    data_source,
    measure,
    semantic_layer,
)

from ._provider import scripted_chat

DICTIONARY = """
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
      - name: emea
        description: EMEA rows only.
        expr: region = 'EMEA'
      - name: total_revenue
        description: Revenue over every order line.
        expr: SUM(revenue)
"""

NOTE = "Bookings are recognised in the region the order shipped from."


def sales() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "revenue": [500.0, 900.0, 300.0],
            "region": ["EMEA", "Americas", "EMEA"],
        }
    )


@measure(description="Total revenue for one region.")
def region_revenue(
    region: Annotated[str, Field(description="Which region to total.")],
) -> float:
    rows = sales()
    return float(rows[rows["region"] == region]["revenue"].sum())


@pytest.fixture
def sales_commons(tmp_path: Path) -> Commons:
    dictionary = tmp_path / "data-dict.yaml"
    dictionary.write_text(DICTIONARY, encoding="utf-8")
    notes = tmp_path / "policy.md"
    notes.write_text(NOTE, encoding="utf-8")
    return Commons(
        data_sources={"sales_db": data_source(sales=sales(), dictionary=dictionary)},
        semantic_layer=semantic_layer(region_revenue),
        context_layer=context_layer(files=[notes]),
    )


def test_measure_runs_the_measure(sales_commons: Commons) -> None:
    assert sales_commons.measure("region_revenue", {"region": "EMEA"}) == 800.0


def test_measure_names_the_measures_when_one_is_missing(
    sales_commons: Commons,
) -> None:
    with pytest.raises(ValueError, match="Measures: region_revenue"):
        sales_commons.measure("nope")


def test_metrics_returns_a_table(sales_commons: Commons) -> None:
    result = sales_commons.metrics("total_revenue", dimensions=["region"])

    assert isinstance(result, pa.Table)
    totals = dict(
        zip(
            result.column("region").to_pylist(),
            result.column("total_revenue").to_pylist(),
            strict=True,
        )
    )
    assert totals == {"EMEA": 800.0, "Americas": 900.0}


def test_metrics_reads_where_as_a_string_or_triples(sales_commons: Commons) -> None:
    from_string = sales_commons.metrics("total_revenue", where="region = 'EMEA'")
    from_triple = sales_commons.metrics("total_revenue", where=("region", "=", "EMEA"))

    assert from_string.to_pylist() == [{"total_revenue": 800.0}]
    assert from_triple.to_pylist() == from_string.to_pylist()


def test_run_sql_expands_definitions(sales_commons: Commons) -> None:
    result = sales_commons.run_sql("SELECT SUM(revenue) AS r FROM sales WHERE {{emea}}")

    assert result.to_pylist() == [{"r": 800.0}]


def test_run_sql_refuses_a_write(sales_commons: Commons) -> None:
    with pytest.raises(ValueError, match="DELETE"):
        sales_commons.run_sql("DELETE FROM sales")


def test_search_names_the_object_methods(sales_commons: Commons) -> None:
    text = sales_commons.search("region revenue")

    assert 'Run with `.measure("region_revenue")`.' in text


def test_context_and_describe_return_text(sales_commons: Commons) -> None:
    assert NOTE in sales_commons.context("bookings region")
    assert "revenue" in sales_commons.describe("sales")


def test_printing_lists_contents_and_methods(sales_commons: Commons) -> None:
    overview = repr(sales_commons)

    for expected in ("region_revenue", "Governed metrics: 1", "sales_db", "run_sql("):
        assert expected in overview


def test_an_agent_answers_over_a_commons(sales_commons: Commons) -> None:
    agent = Agent(scripted_chat(), commons=sales_commons)

    assert agent.commons is sales_commons
    assert {"run_sql", "search_context"} <= set(agent._tools)


def test_the_old_call_still_builds_an_agent_with_a_warning() -> None:
    with pytest.warns(FutureWarning, match="deprecated in commons 0.2.0") as caught:
        agent: Any = Commons(scripted_chat(), data_source(sales=sales()))

    assert isinstance(agent, Agent)
    assert isinstance(agent.commons, Commons)
    assert [warning.filename for warning in caught] == [__file__]


def test_commons_takes_keyword_arguments_only() -> None:
    with pytest.raises(TypeError):
        Commons(data_source(sales=sales()))  # type: ignore[misc]


def test_an_empty_result_keeps_its_columns(sales_commons: Commons) -> None:
    result = sales_commons.run_sql("SELECT region, revenue FROM sales WHERE 1 = 0")

    assert result.num_rows == 0
    assert result.column_names == ["region", "revenue"]


def test_a_measure_that_reports_an_error_raises() -> None:
    @measure(description="A measure that fails.")
    def broken() -> ContentToolResult:
        return ContentToolResult(value=None, error=ValueError("warehouse is down"))

    failing = Commons(
        data_sources=data_source(sales=sales()), semantic_layer=semantic_layer(broken)
    )

    with pytest.raises(RuntimeError, match="warehouse is down"):
        failing.measure("broken")


def test_instructions_are_read_when_the_commons_is_built(tmp_path: Path) -> None:
    path = tmp_path / "instructions.md"
    path.write_text("Prefer fiscal-year comparisons.\n", encoding="utf-8")
    built = Commons(data_sources=data_source(sales=sales()), instructions=str(path))
    path.unlink()

    assert "  Prefer fiscal-year comparisons." in repr(built)
    agent = Agent(scripted_chat(), commons=built)
    assert "Prefer fiscal-year comparisons." in (agent.system_prompt or "")


def test_an_empty_result_keeps_a_repeated_column(sales_commons: Commons) -> None:
    result = sales_commons.run_sql("SELECT 1 AS x, 2 AS x FROM sales WHERE 1 = 0")

    assert result.column_names == ["x", "x"]


def test_the_overview_counts_only_models_not_read_yet() -> None:
    from commons._data_source import TableId
    from commons._semantic_models import SemanticModel, SemanticStub

    source = data_source(sales=sales())
    for label in ("revenue", "churn"):
        source.semantic_stubs[label] = SemanticStub(
            id=TableId(label), backend="snowflake_semantic_view"
        )
    built = Commons(data_sources=source)
    assert "Semantic models not read yet: 2." in repr(built)
    assert ".metrics(" in repr(built)

    source.semantic_models["revenue"] = SemanticModel(
        id=TableId("revenue"), name="revenue", backend="snowflake_semantic_view"
    )

    assert "Semantic models not read yet: 1." in repr(built)
