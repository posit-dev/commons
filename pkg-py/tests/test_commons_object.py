"""The Commons object, used from code without a model.

A person or a script runs the same measures, governed metrics, and queries an
agent would, and gets the rows back as an Arrow table. These tests run each
method over a real DuckDB or SQLite source, or over a fake warehouse where the
method needs a warehouse's semantic models. The text the methods return is
pinned for both packages by the shared fixtures in tests/shared/.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Annotated, Any

import pandas as pd
import pyarrow as pa
import pytest
import sqlalchemy
from chatlas import ContentToolResult
from pydantic import Field

from commons import (
    Agent,
    Commons,
    DataSource,
    Injected,
    context_layer,
    data_source,
    measure,
    semantic_layer,
)

from ._provider import scripted_chat
from ._warehouse import FakeWarehouse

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
    with pytest.raises(ValueError, match="Registered measures: region_revenue"):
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


@pytest.mark.parametrize(
    "where",
    [
        "region = 'EMEA'",
        ("region", "=", "EMEA"),
        [("region", "=", "EMEA"), ("revenue", ">", 0)],
        {"column": "region", "op": "=", "value": "EMEA"},
        [{"column": "region", "op": "=", "value": "EMEA"}, ["revenue", ">", "0"]],
    ],
    ids=["string", "triple", "triples", "mapping", "mapping-and-list"],
)
def test_metrics_reads_where_in_each_shape(sales_commons: Commons, where: Any) -> None:
    result = sales_commons.metrics("total_revenue", where=where)

    assert result.to_pylist() == [{"total_revenue": 800.0}]


@pytest.mark.parametrize("where", [("region", "="), 3, ["region = 'EMEA'"]])
def test_metrics_refuses_where_in_another_shape(
    sales_commons: Commons, where: Any
) -> None:
    with pytest.raises(ValueError, match="`where` must be simple conditions"):
        sales_commons.metrics("total_revenue", where=where)


def test_metrics_takes_one_name_or_a_list(sales_commons: Commons) -> None:
    one = sales_commons.metrics("total_revenue", dimensions="region", filters="emea")
    listed = sales_commons.metrics(
        ["total_revenue"], dimensions=["region"], filters=["emea"]
    )

    assert (
        one.to_pylist()
        == listed.to_pylist()
        == [{"region": "EMEA", "total_revenue": 800.0}]
    )


def test_run_sql_expands_definitions(sales_commons: Commons) -> None:
    result = sales_commons.run_sql("SELECT SUM(revenue) AS r FROM sales WHERE {{emea}}")

    assert result.to_pylist() == [{"r": 800.0}]


def test_run_sql_refuses_a_write_before_querying(sales_commons: Commons) -> None:
    with pytest.raises(ValueError, match="DELETE") as raised:
        sales_commons.run_sql("DELETE FROM sales")

    # Refused by run_sql's own check, so the message is about run_sql's query
    # and the source is never asked to run it.
    assert "query" not in [entry.name for entry in raised.traceback]


def test_search_names_the_object_methods(sales_commons: Commons) -> None:
    text = sales_commons.search("region revenue")

    assert 'Run with `.measure("region_revenue")`.' in text


def test_context_and_describe_return_text(sales_commons: Commons) -> None:
    assert NOTE in sales_commons.context("bookings region")
    assert "revenue" in sales_commons.describe("sales")


def test_printing_lists_contents_and_methods(sales_commons: Commons) -> None:
    overview = repr(sales_commons)

    for expected in ("region_revenue", "Trusted metrics: 1", "sales_db"):
        assert expected in overview
    # Shown only because the object has measures and context to search.
    assert ".measure(name, arguments=None)" in overview
    assert ".context(query)" in overview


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


def test_the_old_call_by_keyword_builds_an_agent_with_its_options() -> None:
    with pytest.warns(FutureWarning, match="deprecated in commons 0.2.0") as caught:
        agent: Any = Commons(
            client=scripted_chat(),
            data_sources=data_source(sales=sales()),
            instructions="Prefer fiscal years.",
            network="none",
        )

    assert isinstance(agent, Agent)
    assert "Prefer fiscal years." in (agent.system_prompt or "")
    assert [warning.filename for warning in caught] == [__file__]


def test_the_old_call_without_data_sources_says_so() -> None:
    with (
        pytest.warns(FutureWarning),
        pytest.raises(TypeError, match="missing its data_sources"),
    ):
        Commons(scripted_chat())


def test_commons_takes_keyword_arguments_only() -> None:
    with pytest.raises(TypeError, match=r"Commons\(data_sources=...\)"):
        Commons(data_source(sales=sales()))  # type: ignore[call-overload]


def test_an_empty_result_keeps_its_columns(sales_commons: Commons) -> None:
    result = sales_commons.run_sql("SELECT region, revenue FROM sales WHERE 1 = 0")

    assert result.num_rows == 0
    assert result.column_names == ["region", "revenue"]


def test_a_measure_returns_what_it_returns() -> None:
    """A measure that builds its own tool result hands it back whole."""
    frame = sales()

    @measure(description="Revenue with the rows behind it.")
    def with_rows() -> ContentToolResult:
        return ContentToolResult(value="1700", extra={"data": frame})

    built = Commons(
        data_sources=data_source(sales=sales()),
        semantic_layer=semantic_layer(with_rows),
    )

    result = built.measure("with_rows")

    assert isinstance(result, ContentToolResult)
    assert result.value == "1700"
    assert result.extra is not None and result.extra["data"] is frame


def test_measure_arguments_can_be_json(sales_commons: Commons) -> None:
    assert sales_commons.measure("region_revenue", '{"region": "EMEA"}') == 800.0


def test_measures_and_queries_from_many_threads_each_get_their_own_answer() -> None:
    """Documents call commons from threads of their own, beside the agent's tools.

    A measure holds its source's connection directly, so it must still take
    turns with queries on that source, or either one reads the other's rows.
    """

    @measure(description="Every order line's revenue.")
    def revenues(sales_db: Injected[Any]) -> list[float]:
        cursor = sales_db.execute("SELECT revenue FROM sales ORDER BY revenue")
        return [row[0] for row in cursor.fetchall()]

    built = Commons(
        data_sources={"sales_db": data_source(sales=sales())},
        semantic_layer=semantic_layer(revenues),
    )
    calls = [
        lambda: built.measure("revenues"),
        lambda: built.run_sql("SELECT region FROM sales ORDER BY region").to_pylist(),
    ]
    expected = [call() for call in calls]

    with ThreadPoolExecutor(8) as pool:
        futures = [(i % 2, pool.submit(calls[i % 2])) for i in range(400)]

    assert all(future.result() == expected[i] for i, future in futures)


def test_measures_reaching_shared_sources_by_other_names_do_not_deadlock() -> None:
    """Two names can stand for one source, so lock order cannot follow the names."""
    first = data_source(sales=sales())
    second = data_source(sales=sales())

    @measure(description="Rows in both sources.")
    def forward(a: Injected[Any], b: Injected[Any]) -> int:
        return len(a.execute("SELECT * FROM sales").fetchall()) + len(
            b.execute("SELECT * FROM sales").fetchall()
        )

    @measure(description="Rows in both sources, named the other way round.")
    def backward(c: Injected[Any], z: Injected[Any]) -> int:
        return len(c.execute("SELECT * FROM sales").fetchall()) + len(
            z.execute("SELECT * FROM sales").fetchall()
        )

    # By name, `forward` would lock first then second, and `backward` the reverse.
    built = Commons(
        data_sources={"a": first, "z": first, "b": second, "c": second},
        semantic_layer=semantic_layer(forward, backward),
    )
    results: list[int] = []

    def run(name: str) -> None:
        for _ in range(300):
            results.append(built.measure(name))

    threads = [
        threading.Thread(target=run, args=(name,), daemon=True)
        for name in ["forward", "backward"] * 2
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not any(thread.is_alive() for thread in threads), "the measures deadlocked"
    assert results == [6] * 1200


def test_instructions_are_read_when_the_commons_is_built(tmp_path: Path) -> None:
    path = tmp_path / "instructions.md"
    path.write_text("Prefer fiscal-year comparisons.\n", encoding="utf-8")
    built = Commons(data_sources=data_source(sales=sales()), instructions=str(path))
    path.unlink()

    assert "  Prefer fiscal-year comparisons." in repr(built)
    agent = Agent(scripted_chat(), commons=built)
    assert "Prefer fiscal-year comparisons." in (agent.system_prompt or "")


@pytest.mark.parametrize("where", ["1 = 0", "1 = 1"], ids=["empty", "rows"])
def test_a_result_keeps_a_repeated_column(sales_commons: Commons, where: str) -> None:
    result = sales_commons.run_sql(f"SELECT 1 AS x, 2 AS x FROM sales WHERE {where}")

    assert result.column_names == ["x", "x"]
    assert [result.column(i).to_pylist() for i in (0, 1)] == (
        [[], []] if where == "1 = 0" else [[1] * 3, [2] * 3]
    )


def test_a_value_arrow_cannot_type_becomes_text(sales_commons: Commons) -> None:
    result = sales_commons.run_sql(
        "SELECT 170141183460469231731687303715884105727::HUGEINT AS big"
    )

    assert result.column("big").to_pylist() == [
        "170141183460469231731687303715884105727"
    ]


def test_a_sqlalchemy_result_keeps_its_columns(tmp_path: Path) -> None:
    engine = sqlalchemy.create_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    with engine.begin() as connection:
        connection.execute(sqlalchemy.text("CREATE TABLE sales (region TEXT, n INT)"))
        connection.execute(sqlalchemy.text("INSERT INTO sales VALUES ('EMEA', 1)"))
    built = Commons(data_sources=data_source(engine, tables=["sales"]))

    empty = built.run_sql("SELECT region, n FROM sales WHERE 1 = 0")
    mixed = built.run_sql("SELECT n AS v FROM sales UNION ALL SELECT 'x'")

    assert empty.column_names == ["region", "n"]
    assert mixed.column("v").to_pylist() == ["1", "x"]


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


def test_two_agents_share_one_commons(sales_commons: Commons) -> None:
    """Agents over one object keep their own conversation state."""
    first = Agent(scripted_chat(), commons=sales_commons)
    second = Agent(scripted_chat(), commons=sales_commons)

    assert first.commons is second.commons is sales_commons
    assert first._handles is not second._handles
    assert first._first_touch is not second._first_touch
    assert first.system_prompt == second.system_prompt


def test_an_agent_shares_the_context_layer_of_its_commons(
    sales_commons: Commons,
) -> None:
    """An agent searches the same context index as the object it was built from.

    Building that index is slow, so an agent must reuse the object's layer
    rather than build a second one.
    """
    agent = Agent(scripted_chat(), commons=sales_commons)

    assert agent._context_layer is not None
    assert agent._context_layer is sales_commons._context_layer


REVENUE_MODEL = """name: revenue
tables:
  - name: orders
    base_table: {database: ANALYTICS, schema: PUBLIC, table: ORDERS}
    dimensions:
      - name: region
    metrics:
      - name: revenue
        description: Booked revenue.
verified_queries:
  - name: all_orders
    question: Which orders are there?
    sql: SELECT * FROM "ANALYTICS"."PUBLIC"."ORDERS"
"""


def warehouse_commons() -> tuple[Commons, FakeWarehouse]:
    warehouse = FakeWarehouse(semantic_views={"REVENUE_MODEL": REVENUE_MODEL})
    source = DataSource._from_warehouse(
        warehouse, ["ANALYTICS.PUBLIC.REVENUE_MODEL"], None, None
    )
    return Commons(data_sources=source), warehouse


def test_metrics_runs_a_warehouse_semantic_metric_with_where() -> None:
    built, warehouse = warehouse_commons()

    result = built.metrics("revenue", dimensions="region", where="region = 'EMEA'")

    assert result.to_pylist() == [{"revenue": 1200.0}]
    assert 'WHERE ("orders"."region" = \'EMEA\')' in warehouse.queries[-1]


def test_calculation_runs_a_verified_query() -> None:
    built, warehouse = warehouse_commons()

    result = built.calculation("all_orders")

    assert isinstance(result, pa.Table)
    assert warehouse.queries[-1] == 'SELECT * FROM "ANALYTICS"."PUBLIC"."ORDERS"'


def test_calculation_names_the_queries_when_one_is_missing() -> None:
    built, _ = warehouse_commons()

    with pytest.raises(ValueError, match="all_orders"):
        built.calculation("nope")


def test_rows_from_a_fake_are_read_by_column_name() -> None:
    """A backend that returns plain dicts may order or omit keys per row."""
    from commons._commons import _as_table

    table = _as_table([{"a": 1, "b": 2}, {"b": 3, "a": 4}, {"a": 5, "c": 6}])

    assert table.to_pydict() == {
        "a": [1, 4, 5],
        "b": [2, 3, None],
        "c": [None, None, 6],
    }


def test_an_arrow_result_is_returned_as_the_backend_gave_it() -> None:
    from commons._backends import Rows
    from commons._commons import _as_table

    arrow = pa.table({"x": pa.array([1, None], pa.int32()), "y": ["a", "b"]})
    rows = Rows(arrow.column_names, table=arrow)

    assert rows == [{"x": 1, "y": "a"}, {"x": None, "y": "b"}]
    assert _as_table(rows) is arrow
