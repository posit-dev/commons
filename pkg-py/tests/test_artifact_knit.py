"""Documents knit in their own sandboxed session as they stream.

A document's numbers must come from code that runs when it renders, so each
test here runs real cells in a real worker, with `commons` calls answered by a
real Commons over DuckDB. What a reader sees is the HTML each piece becomes,
and what the model is told is the list of errors, so those are what the tests
check.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from pathlib import Path
from typing import Any, cast

import pandas as pd
import pyarrow as pa
import pytest

from commons import Commons, data_source
from commons._artifact_knit import (
    KNIT_INIT,
    ArtifactRun,
    KnitOutcome,
    ask_host,
    merge_code_folds,
    resolve_artifact_input,
)
from commons._execution._driver import Worker
from commons._execution._protocol import Result, decode_value, encode_value
from commons._execution._sandbox import protection_mode

try:
    _PROTECTION = protection_mode()
except RuntimeError:
    _PROTECTION = None

needs_worker = pytest.mark.skipif(
    _PROTECTION is None or os.name != "posix",
    reason="this host cannot sandbox the worker",
)

DICTIONARY = """
name: retail sales
tables:
  - name: sales
    description: One row per order line.
    columns:
      - name: revenue
        type: number(quantity)
      - name: region
        type: enum
        values: [Americas, EMEA]
    definitions:
      - name: total_revenue
        description: Revenue over every order line.
        expr: SUM(revenue)
"""


@pytest.fixture
def sales_commons(tmp_path: Path) -> Commons:
    dictionary = tmp_path / "data-dict.yaml"
    dictionary.write_text(DICTIONARY, encoding="utf-8")
    frame = pd.DataFrame(
        {"revenue": [500.0, 900.0, 300.0], "region": ["EMEA", "Americas", "EMEA"]}
    )
    return Commons(
        data_sources={"sales_db": data_source(sales=frame, dictionary=dictionary)}
    )


class Recorder:
    """Collects what a run sends the view."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.lock = threading.Lock()

    def __call__(self, event: dict[str, Any]) -> None:
        with self.lock:
            self.events.append(event)


def quick_worker(**kwargs: Any) -> Worker:
    return Worker(call_timeout=10, interrupt_grace=2, **kwargs)


def knit(
    source: str, commons: Any = None, recorder: Recorder | None = None
) -> KnitOutcome:
    run = ArtifactRun(
        "report",
        "Report",
        resolve=lambda method, args: resolve_artifact_input(commons, method, args),
        notify=recorder or Recorder(),
        worker=quick_worker,
    )
    try:
        return run.finish(source).result(timeout=60)
    finally:
        run.close()


@needs_worker
def test_cells_and_inline_expressions_knit_with_data_from_commons(
    sales_commons: Commons,
) -> None:
    source = (
        "---\ntitle: Revenue\nsubtitle: By region\n---\n\n"
        "```{python}\n"
        "revenue = commons.metrics('total_revenue', dimensions=['region'])\n"
        "revenue.sort_values('region')\n"
        "```\n\n"
        "EMEA brought in `{python} int(revenue.set_index('region').loc['EMEA', 'total_revenue'])`.\n"
    )
    outcome = knit(source, sales_commons)

    assert outcome.errors == []
    page = "\n".join(outcome.html)
    assert "<h1>Revenue</h1>" in page
    assert '<p class="subtitle">By region</p>' in page
    assert '<details class="commons-code"><summary>Code</summary>' in page
    assert "<td>Americas</td>" in page
    assert "EMEA brought in 800." in page


@needs_worker
def test_printed_output_figures_and_errors_reach_the_page() -> None:
    source = (
        "```{python}\nprint('hello from the cell')\n```\n\n"
        "```{python}\n"
        "import matplotlib.pyplot as plt\n"
        "plt.plot([1, 2, 3])\n"
        "```\n\n"
        "```{python}\n#| label: broken\nundefined_name\n```\n"
    )
    outcome = knit(source)

    page = "\n".join(outcome.html)
    assert "hello from the cell" in page
    assert '<img src="data:image/png;base64,' in page
    assert '<div class="commons-cell-error">' in page
    assert len(outcome.errors) == 1
    assert outcome.errors[0].startswith("Cell 3 (`broken`): NameError")


@needs_worker
def test_a_cell_in_another_engine_is_an_error_and_later_cells_still_run() -> None:
    outcome = knit("```{r}\n1 + 1\n```\n\n```{python}\n6 * 7\n```\n")

    assert outcome.errors == ["Cell 1: Only Python cells run, not `r`."]
    assert "42" in "\n".join(outcome.html)


@needs_worker
def test_a_cell_that_ends_the_session_leaves_later_cells_a_fresh_one(
    sales_commons: Commons,
) -> None:
    source = (
        "```{python}\nimport os\nos._exit(1)\n```\n\n"
        "```{python}\nlen(commons.run_sql('SELECT * FROM sales'))\n```\n"
    )
    outcome = knit(source, sales_commons)

    assert len(outcome.errors) == 1
    assert outcome.errors[0].startswith("Cell 1:")
    assert "<pre><code>3\n</code></pre>" in outcome.html[-1]


@needs_worker
def test_an_integer_column_with_nulls_reaches_pandas_exactly(
    sales_commons: Commons,
) -> None:
    pytest.importorskip("pandas")
    query = (
        "SELECT CAST(9007199254740993 AS BIGINT) AS n "
        "UNION ALL SELECT CAST(NULL AS BIGINT)"
    )
    outcome = knit(
        f'```{{python}}\nt = commons.run_sql("{query}")\nprint(t["n"].max())\n```\n',
        sales_commons,
    )

    assert outcome.errors == []
    assert "9007199254740993" in "\n".join(outcome.html)


@needs_worker
def test_a_pandas_table_reaches_the_document_with_its_index_and_exact_integers() -> (
    None
):
    frame = pd.DataFrame(
        {"n": pd.Series([9007199254740993, None], dtype=object), "m": [1, None]}
    ).set_axis([10, 11])
    outcome = knit(
        "```{python}\nt = commons.metrics(['n'])\n"
        "print(t['n'].tolist(), t['m'].tolist(), t.index.tolist())\n```\n",
        _FakeCommons(frame),
    )

    assert outcome.errors == []
    assert "[9007199254740993, &lt;NA&gt;] [1.0, nan] [10, 11]" in "\n".join(
        outcome.html
    )


@needs_worker
@pytest.mark.parametrize(
    "value",
    [
        pd.Series([9007199254740993, None], dtype=object, name="n"),
        pytest.param(
            pd.DataFrame(
                {0: [1.5, 2.5], "n": pd.Series([9007199254740993, None], dtype=object)}
            ).set_axis(pd.Index([7, 8], name=0)),
            # Arrow warns that it names the column and the index "0".
            marks=pytest.mark.filterwarnings("ignore:The DataFrame has"),
        ),
        pa.Table.from_pandas(
            pd.DataFrame(
                {"n": pd.Series([9007199254740993, None], dtype=object)}
            ).set_axis([7, 8])
        ).select(["n"]),
        pa.Table.from_pandas(
            pd.DataFrame(
                {
                    "i": [1, 2],
                    "j": [3, 4],
                    "n": pd.Series([9007199254740993, None], dtype=object),
                }
            ).set_index(["i", "j"])
        ).select(["i", "n"]),
    ],
    ids=[
        "series",
        "index-named-like-a-column",
        "selected-without-its-index",
        "selected-with-an-index-first",
    ],
)
def test_a_pandas_value_keeps_every_column_exact_in_the_document(value: Any) -> None:
    outcome = knit(
        "```{python}\nt = commons.metrics(['n'])\nprint(t['n'].tolist())\n"
        "print(t.iloc[:, 0].tolist())\n```\n",
        _FakeCommons(value),
    )

    assert outcome.errors == []
    page = "\n".join(outcome.html)
    assert "[9007199254740993, &lt;NA&gt;]" in page
    if isinstance(value, pd.DataFrame):
        assert "[1.5, 2.5]" in page


@needs_worker
def test_a_commons_call_the_host_refuses_is_the_cells_error(
    sales_commons: Commons,
) -> None:
    outcome = knit(
        "```{python}\ncommons.run_sql('DELETE FROM sales')\n```\n", sales_commons
    )

    assert len(outcome.errors) == 1
    assert "`commons.run_sql()` failed:" in outcome.errors[0]
    assert "disallowed operation: DELETE" in outcome.errors[0]


@needs_worker
def test_an_unchanged_cell_is_not_run_again_as_the_source_grows() -> None:
    recorder = Recorder()
    run = ArtifactRun(
        "report",
        "Report",
        resolve=lambda method, args: None,
        notify=recorder,
        worker=quick_worker,
    )
    cell = "```{python}\nimport random\nrandom.random()\n```\n"
    try:
        run.update(cell, complete=False)
        run.update(cell + "\nMore prose", complete=False)
        outcome = run.finish(cell + "\nMore prose.\n").result(timeout=60)
    finally:
        run.close()

    # One run means one value: every piece update shows the same number.
    cell_html = {
        piece["html"]
        for event in recorder.events
        if event["type"] == "pieces"
        for piece in event["pieces"]
        if "commons-code" in piece["html"]
    }
    assert len(cell_html) == 1
    assert outcome.errors == []


@needs_worker
def test_an_inline_expression_that_raises_is_an_error_in_place_of_its_value() -> None:
    """The model learns which expression failed, and the reader sees no stale value."""
    outcome = knit("Value: `{python} undefined_name`.\n")

    assert len(outcome.errors) == 1
    assert outcome.errors[0].startswith("Inline `{python} undefined_name`:")
    assert "NameError" in outcome.errors[0]
    page = "\n".join(outcome.html)
    assert 'Value: <span class="commons-inline-error"' in page


@needs_worker
def test_a_unit_whose_text_changes_runs_again() -> None:
    """An edited expression must show its new value, not the first one's.

    The edit comes after the first value is on the page, so the test covers
    a unit that already ran, not only one still waiting in the queue.
    """
    recorder = Recorder()
    run = ArtifactRun(
        "report",
        "Report",
        resolve=lambda method, args: None,
        notify=recorder,
        worker=quick_worker,
    )

    def shown(text: str) -> bool:
        with recorder.lock:
            return any(
                text in piece["html"]
                for event in recorder.events
                if event["type"] == "pieces"
                for piece in event["pieces"]
            )

    try:
        run.update("Value: `{python} 1`.\n", complete=False)
        deadline = time.monotonic() + 60
        while not shown("Value: 1.") and time.monotonic() < deadline:
            time.sleep(0.05)
        assert shown("Value: 1.")
        outcome = run.finish("Value: `{python} 2`.\n").result(timeout=60)
    finally:
        run.close()

    assert outcome.errors == []
    page = "\n".join(outcome.html)
    assert "Value: 2." in page
    assert "Value: 1." not in page


def test_invalid_frontmatter_is_the_runs_only_error() -> None:
    recorder = Recorder()
    outcome = knit("---\ntitle: A\nengine: knitr\n---\n\nBody.\n", recorder=recorder)

    assert outcome.html == []
    assert len(outcome.errors) == 1
    assert [e["status"] for e in recorder.events if e["type"] == "status"] == ["failed"]


def test_prose_streams_to_the_view_as_pieces() -> None:
    recorder = Recorder()
    run = ArtifactRun("report", "Report", resolve=lambda m, a: None, notify=recorder)
    run.update("---\ntitle: Notes\n---\n\nFirst block.\n\nSecond", complete=False)
    run.update(
        "---\ntitle: Notes\n---\n\nFirst block.\n\nSecond block.", complete=False
    )
    run.cancel()

    first, second = (e for e in recorder.events if e["type"] == "pieces")
    assert first["count"] == 3
    assert [p["index"] for p in first["pieces"]] == [0, 1, 2]
    # Only the piece that changed is sent again.
    assert second["pieces"] == [{"index": 2, "html": "<p>Second block.</p>\n"}]


def test_a_document_can_call_only_the_trusted_calculations_and_sql(
    sales_commons: Commons,
) -> None:
    with pytest.raises(ValueError, match="only"):
        resolve_artifact_input(sales_commons, "context", {"query": "x"})
    with pytest.raises(ValueError, match="strings, numbers"):
        resolve_artifact_input(sales_commons, "run_sql", {"query": object()})
    table = resolve_artifact_input(
        sales_commons, "run_sql", {"query": "SELECT count(*) AS n FROM sales"}
    )
    assert table.column("n").to_pylist() == [3]


def test_adjacent_code_folds_merge_into_one() -> None:
    fold = '<details class="commons-code"><summary>Code</summary>'
    pieces = [
        f"{fold}<pre>a</pre></details>\n",
        f"{fold}<pre>b</pre></details>\n<p>out</p>",
    ]
    merged = merge_code_folds(pieces)
    assert merged[0] == f"{fold}<pre>a</pre><pre>b</pre></details>\n"
    assert merged[1] == "<p>out</p>"


def test_a_measure_returning_a_numpy_number_reaches_the_document(
    tmp_path: Path,
) -> None:
    import numpy as np

    from commons import measure, semantic_layer

    @measure(description="Count the orders.")
    def order_count() -> Any:
        return np.int64(3)

    dictionary = tmp_path / "data-dict.yaml"
    dictionary.write_text(DICTIONARY, encoding="utf-8")
    commons = Commons(
        data_sources={
            "sales_db": data_source(
                sales=pd.DataFrame({"revenue": [1.0], "region": ["EMEA"]}),
                dictionary=dictionary,
            )
        },
        semantic_layer=semantic_layer(order_count),
    )
    assert resolve_artifact_input(commons, "measure", {"name": "order_count"}) == 3


def test_measure_values_reach_documents_as_exact_plain_values(tmp_path: Path) -> None:
    from decimal import Decimal
    from fractions import Fraction

    import numpy as np

    from commons import measure, semantic_layer

    @measure(description="Counts by region.")
    def counts() -> Any:
        return {
            "EMEA": np.int64(2),
            "all": [np.float64(1.5)],
            "grew": np.bool_(True),
            "half": Fraction(1, 2),
            "whole": Fraction(2**60 + 1, 1),
            "price": Decimal("0.25"),
        }

    @measure(description="A ratio.")
    def ratio() -> Any:
        return Fraction(1, 3)

    dictionary = tmp_path / "data-dict.yaml"
    dictionary.write_text(DICTIONARY, encoding="utf-8")
    commons = Commons(
        data_sources={
            "sales_db": data_source(
                sales=pd.DataFrame({"revenue": [1.0], "region": ["EMEA"]}),
                dictionary=dictionary,
            )
        },
        semantic_layer=semantic_layer(counts, ratio),
    )
    value = resolve_artifact_input(commons, "measure", {"name": "counts"})
    assert value == {
        "EMEA": 2,
        "all": [1.5],
        "grew": True,
        "half": 0.5,
        "whole": 2**60 + 1,
        "price": 0.25,
    }
    assert type(value["EMEA"]) is int
    assert type(value["grew"]) is bool
    # A float would round a third, so it is refused rather than changed.
    with pytest.raises(ValueError, match="neither a table nor a value"):
        resolve_artifact_input(commons, "measure", {"name": "ratio"})


def test_a_measures_styled_table_reaches_documents_as_its_data(tmp_path: Path) -> None:
    from great_tables import GT

    from commons import measure, semantic_layer

    @measure(description="A styled table.")
    def styled() -> Any:
        return GT(pd.DataFrame({"n": [1, 2]}))

    dictionary = tmp_path / "data-dict.yaml"
    dictionary.write_text(DICTIONARY, encoding="utf-8")
    commons = Commons(
        data_sources={
            "sales_db": data_source(
                sales=pd.DataFrame({"revenue": [1.0], "region": ["EMEA"]}),
                dictionary=dictionary,
            )
        },
        semantic_layer=semantic_layer(styled),
    )
    value = resolve_artifact_input(commons, "measure", {"name": "styled"})
    assert value.column("n").to_pylist() == [1, 2]


def test_a_long_double_a_float_would_round_is_refused() -> None:
    import numpy as np

    third = np.longdouble(1) / np.longdouble(3)
    if float(third) == third:
        pytest.skip("this platform's long double is a float")
    with pytest.raises(ValueError, match="neither a table nor a value"):
        resolve_artifact_input(_FakeCommons([third]), "metrics", {})


@pytest.mark.parametrize("shape", [(), (1,)])
def test_a_numpy_array_is_refused_rather_than_unwrapped(shape: tuple[int, ...]) -> None:
    import numpy as np

    with pytest.raises(ValueError, match="neither a table nor a value"):
        resolve_artifact_input(_FakeCommons(np.full(shape, 3)), "metrics", {})


def test_a_decimal_with_more_digits_than_json_allows_is_refused() -> None:
    from decimal import Decimal

    with pytest.raises(ValueError, match="neither a table nor a value"):
        resolve_artifact_input(_FakeCommons(Decimal("1e1000000000")), "metrics", {})


def test_a_numpy_date_is_refused_rather_than_made_a_number() -> None:
    import numpy as np

    with pytest.raises(ValueError, match="neither a table nor a value"):
        resolve_artifact_input(
            _FakeCommons(np.datetime64("2026-01-01T00:00:00.000000000")),
            "metrics",
            {},
        )


def test_an_answer_is_refused_only_when_its_reply_passes_the_channel_limit() -> None:
    from commons._execution._protocol import STREAM_LIMIT

    # Larger than half the limit, which still fits.
    fits = "x" * (STREAM_LIMIT * 3 // 5)
    assert resolve_artifact_input(_FakeCommons(fits), "metrics", {}) == fits
    with pytest.raises(ValueError, match="can't be sent"):
        resolve_artifact_input(_FakeCommons("x" * STREAM_LIMIT), "metrics", {})


def test_a_decimal_keeps_its_sign_infinity_and_every_digit() -> None:
    import math
    from decimal import Decimal

    value = resolve_artifact_input(
        _FakeCommons(
            [Decimal("-0.00"), Decimal("Infinity"), Decimal(9007199254740993)]
        ),
        "metrics",
        {},
    )
    assert math.copysign(1, value[0]) == -1
    assert value[1] == math.inf
    assert value[2] == 2**53 + 1


def test_a_measures_plot_reaches_documents_as_its_data(tmp_path: Path) -> None:
    from plotnine import aes, geom_col, ggplot

    from commons import measure, semantic_layer

    @measure(description="A plot of counts.")
    def plotted() -> Any:
        frame = pd.DataFrame({"region": ["EMEA", "Americas"], "n": [1, 2]})
        return ggplot(frame, aes("region", "n")) + geom_col()

    dictionary = tmp_path / "data-dict.yaml"
    dictionary.write_text(DICTIONARY, encoding="utf-8")
    commons = Commons(
        data_sources={
            "sales_db": data_source(
                sales=pd.DataFrame({"revenue": [1.0], "region": ["EMEA"]}),
                dictionary=dictionary,
            )
        },
        semantic_layer=semantic_layer(plotted),
    )
    value = resolve_artifact_input(commons, "measure", {"name": "plotted"})
    assert value.column("n").to_pylist() == [1, 2]


class _FakeCommons:
    """A fake `commons` whose metrics answer with a fixed value."""

    def __init__(self, value: Any) -> None:
        self.value = value

    def metrics(self, **kwargs: Any) -> Any:
        return self.value


def test_a_long_table_shows_its_first_rows_and_counts_the_rest() -> None:
    from commons._artifact_knit import _value_markdown

    markdown = _value_markdown(pd.DataFrame({"n": range(120)}))
    assert "| 49 |" in markdown
    assert "| 50 |" not in markdown
    assert "70 more rows not shown" in markdown


def test_a_grouped_table_shows_the_labels_of_its_rows() -> None:
    """A grouped result's labels are in its index, and its numbers mean nothing without them."""
    from commons._artifact_knit import _value_markdown

    frame = pd.DataFrame({"region": ["a", "b", "a"], "x": [1, 2, 3]})
    grouped = _value_markdown(frame.groupby("region").sum())
    assert "| region | x |" in grouped
    assert "| a | 4 |" in grouped
    stats = _value_markdown(frame.groupby("region").agg({"x": ["mean", "sum"]}))
    assert "| region | x mean | x sum |" in stats


def test_column_names_that_meet_when_flattened_each_keep_a_column() -> None:
    """Two header rows can join into one name, and each column's values must still show."""
    from commons._artifact_knit import _value_markdown

    frame = pd.DataFrame(
        {("sales", "sum"): [1], ("sales sum", ""): [2], ("sales sum", ".1"): [3]}
    )
    markdown = _value_markdown(frame)
    assert "| 1 | 2 | 3 |" in markdown


def test_numeric_column_names_show_in_full() -> None:
    """Two names that round alike must still tell their columns apart."""
    from commons._artifact_knit import _value_markdown

    markdown = _value_markdown(pd.DataFrame({1.00000001: [1], 1.00000002: [2]}))
    assert "1\\.00000001" in markdown
    assert "1\\.00000002" in markdown


def test_missing_values_show_as_missing() -> None:
    """A missing date or number reads the same as any other missing value."""
    from commons._artifact_knit import _value_markdown

    frame = pd.DataFrame(
        {"when": [pd.Timestamp("2020-01-01"), pd.NaT], "x": [1.5, float("nan")]}
    )
    assert "| NA | NA |" in _value_markdown(frame)


@pytest.mark.parametrize("kind", ["arrow", "pandas"])
def test_a_table_with_no_columns_still_counts_its_rows(kind: str) -> None:
    """A selection that keeps no columns says how many rows it had."""
    from commons._artifact_knit import _value_markdown

    table = pa.table({"a": [1, 2]}).select([])
    value = table if kind == "arrow" else pd.DataFrame(index=range(2))
    assert _value_markdown(value).strip() == "A table of 2 rows and no columns."
    # A cell's value reaches the document through the worker protocol.
    crossed = decode_value(encode_value(value))
    assert _value_markdown(crossed).strip() == "A table of 2 rows and no columns."


def test_the_prose_cache_keeps_only_the_latest_renderings() -> None:
    """A block that grows chunk by chunk must not keep every rendering it had.

    The cache is checked directly, since a memory bound shows nowhere else.
    """
    run = ArtifactRun("report", "Report", resolve=lambda m, a: None, notify=Recorder())
    words = ""
    for word in ["One", "two", "three", "four"]:
        words += f" {word}"
        run.update(f"First.\n\nSecond{words}", complete=False)
    run.cancel()
    assert len(run._cache) == 2


class _FakeWorker:
    """A fake session: ``block`` waits until cancelled, anything else answers 1."""

    def __init__(self, **kwargs: Any) -> None:
        pass

    async def run(self, code: str, handles: Any = None) -> Result:
        if code.strip() == "block":
            await asyncio.sleep(100)
        return Result(id="c", value=1)

    async def aclose(self) -> None:
        pass


def test_cancelling_a_long_queue_still_settles_the_run() -> None:
    """Every queued unit settles at once on a cancel, and the outcome must still arrive."""
    units = " ".join(f"`{{python}} {i}`" for i in range(1000))
    source = f"```{{python}}\nblock\n```\n\n{units}\n"
    run = ArtifactRun(
        "report",
        "Report",
        resolve=lambda m, a: None,
        notify=Recorder(),
        worker=cast(Any, _FakeWorker),
    )
    run.update(source)
    outcome = run.finish(source)
    run.cancel()
    assert outcome.result(timeout=10).errors == []


@needs_worker
def test_a_cell_past_the_time_limit_is_its_error_and_the_session_keeps_its_variables() -> (
    None
):
    """The model reads which cell ran out of time, and later cells still see earlier work."""
    run = ArtifactRun(
        "report",
        "Report",
        resolve=lambda m, a: None,
        notify=Recorder(),
        worker=lambda **kwargs: Worker(call_timeout=1, interrupt_grace=2, **kwargs),
    )
    source = (
        "```{python}\nx = 5\n```\n\n```{python}\nwhile True:\n    pass\n```\n\n"
        "Value `{python} x`.\n"
    )
    try:
        outcome = run.finish(source).result(timeout=60)
    finally:
        run.close()

    assert len(outcome.errors) == 1
    assert outcome.errors[0].startswith("Cell 2:")
    assert "time limit" in outcome.errors[0]
    assert "Value 5." in "\n".join(outcome.html)


@needs_worker
def test_editing_a_cell_runs_the_units_after_it_again() -> None:
    """A later unit may read what the edited cell defines, so its value must follow."""
    recorder = Recorder()
    run = ArtifactRun(
        "report",
        "Report",
        resolve=lambda m, a: None,
        notify=recorder,
        worker=quick_worker,
    )

    def shown(text: str) -> bool:
        with recorder.lock:
            return any(
                text in piece["html"]
                for event in recorder.events
                if event["type"] == "pieces"
                for piece in event["pieces"]
            )

    try:
        run.update("```{python}\nx = 1\n```\n\nValue `{python} x`.\n")
        deadline = time.monotonic() + 60
        while not shown("Value 1.") and time.monotonic() < deadline:
            time.sleep(0.05)
        assert shown("Value 1.")
        outcome = run.finish("```{python}\nx = 2\n```\n\nValue `{python} x`.\n")
        outcome = outcome.result(timeout=60)
    finally:
        run.close()

    assert outcome.errors == []
    assert "Value 2." in "\n".join(outcome.html)


def test_a_cell_that_never_closes_is_reported() -> None:
    """A finished document whose last cell has no closing fence ran none of it."""
    outcome = knit("Intro.\n\n```{python}\nx = 1\n")

    assert outcome.errors == ["Cell 1 has no closing fence, so it did not run."]
    assert "commons-cell-error" in "\n".join(outcome.html)


@needs_worker
def test_an_inline_expression_may_have_extra_spaces() -> None:
    """Python reads leading spaces as an indent, which a writer does not mean."""
    outcome = knit("Value `{python}  1 + 1`.\n")

    assert outcome.errors == []
    assert "Value 2." in "\n".join(outcome.html)


def test_documents_calls_on_one_commons_take_turns() -> None:
    """A data source's connection is not safe to use from two threads at once."""

    class _SlowCommons:
        """A fake `commons` that records how many calls overlap."""

        def __init__(self) -> None:
            self.active = 0
            self.most = 0
            self.lock = threading.Lock()

        def run_sql(self, query: str, source: Any = None) -> int:
            with self.lock:
                self.active += 1
                self.most = max(self.most, self.active)
            time.sleep(0.05)
            with self.lock:
                self.active -= 1
            return 1

    commons = _SlowCommons()
    threads = [
        threading.Thread(
            target=resolve_artifact_input, args=(commons, "run_sql", {"query": "x"})
        )
        for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert commons.most == 1


def _document_pandas(table: pa.Table) -> pd.DataFrame:
    """``table`` as the document's ``commons`` turns it into pandas."""
    namespace: dict[str, Any] = {"_host_request": None}
    exec(KNIT_INIT, namespace)  # noqa: S102 - the module's own source
    return namespace["_as_pandas"](table, pd)


def test_a_column_named_like_the_index_keeps_its_own_values() -> None:
    """pandas stores the index after the data, so the last column of the name is the index."""
    frame = pd.DataFrame(
        {"k": [1.5, 2.5], "n": pd.array([9007199254740993, None], dtype="Int64")}
    ).set_axis(pd.Index([7, 8], name="k"))
    out = _document_pandas(pa.Table.from_pandas(frame))

    assert out.iloc[:, 0].tolist() == [1.5, 2.5]
    assert out["n"].tolist()[0] == 9007199254740993
    assert out.index.tolist() == [7, 8]


def test_an_integer_index_with_nulls_stays_exact() -> None:
    frame = pd.DataFrame({"v": [1.5, 2.5]}).set_axis(
        pd.Index(pd.array([2**60 + 1, None], dtype="Int64"), name="k")
    )
    out = _document_pandas(pa.Table.from_pandas(frame))

    assert out.index[0] == 2**60 + 1


@pytest.mark.parametrize("other", [["a"], [2.0], [True]], ids=["text", "float", "bool"])
def test_columns_that_share_a_name_keep_their_own_types(other: list[Any]) -> None:
    """A query can select two columns under one name, and each must stay readable."""
    table = pa.Table.from_arrays([pa.array([2**60 + 1]), pa.array(other)], ["x", "x"])
    out = _document_pandas(table)

    assert list(out.columns) == ["x", "x"]
    assert out.iloc[:, 0].tolist() == [2**60 + 1]
    assert out.iloc[:, 1].tolist() == other
    assert out.iloc[:, 1].dtype == pd.Series(other).dtype


@pytest.mark.parametrize(
    "index",
    [
        pd.Index([10, 20]),
        pd.Index([10, 20], name="k"),
        pd.RangeIndex(10, 12),
        pd.MultiIndex.from_tuples([(1, "x"), (2, "y")], names=["i", None]),
    ],
    ids=["unnamed", "named", "range", "levels"],
)
def test_a_table_that_repeats_a_column_keeps_its_index(index: pd.Index) -> None:
    """A document joins and labels by the index, so losing it gives wrong results."""
    table = pa.Table.from_pandas(pd.DataFrame({"a": [1.5, 2.5]}, index=index))
    out = _document_pandas(table.select([0, *range(table.num_columns)]))

    assert list(out.columns) == ["a", "a"]
    assert out.iloc[:, 1].tolist() == [1.5, 2.5]
    assert out.index.tolist() == index.tolist()
    assert out.index.names == index.names


@pytest.mark.filterwarnings("ignore:The DataFrame has")
@pytest.mark.parametrize(
    ("edit", "expected"),
    [
        (lambda t: t, [[1, 2], [7, 8]]),
        (lambda t: t.select([1, 0]), [[7, 8], [1, 2]]),
        (lambda t: t.select([0]), [[1, 2]]),
        (lambda t: t.select([1]), [[7, 8]]),
        (lambda t: t.select([0, 0]), [[1, 2], [1, 2]]),
        (lambda t: t.set_column(0, "0", pa.array([1.5, 2.5])), [[1.5, 2.5], [7, 8]]),
    ],
    ids=["whole", "reordered", "column", "index", "column-twice", "replaced"],
)
def test_a_column_and_an_index_of_one_name_both_stay_columns(
    edit: Any, expected: list[list[Any]]
) -> None:
    """The table does not record which field is the index, and a guess could swap them."""
    frame = pd.DataFrame({0: [1, 2]}).set_axis(pd.Index([7, 8], name=0))
    out = _document_pandas(edit(pa.Table.from_pandas(frame)))

    assert [out.iloc[:, i].tolist() for i in range(out.shape[1])] == expected
    assert set(out.columns) == {0}
    assert out.index.tolist() == [0, 1]


@pytest.mark.parametrize("label", [None, "k"])
def test_a_column_added_under_the_index_name_does_not_replace_the_index(
    label: str | None,
) -> None:
    index = pd.Index([7, 8], name=label)
    table = pa.Table.from_pandas(pd.DataFrame({"a": [1.5, 2.5]}, index=index))
    name = table.column_names[1]
    out = _document_pandas(table.append_column(name, pa.array(["p", "q"])))

    assert list(out.columns) == ["a", name, name]
    assert out[name].to_numpy().tolist() == [[7, "p"], [8, "q"]]


@pytest.mark.parametrize("dtype", ["string", "str"])
def test_text_replaced_by_bytes_stays_bytes(dtype: str) -> None:
    frame = pd.DataFrame({"a": pd.array(["p"], dtype=dtype)})  # pyrefly: ignore
    raw = pa.array([b"\xff"], pa.large_binary())
    out = _document_pandas(pa.Table.from_pandas(frame).set_column(0, "a", raw))

    assert out["a"].tolist() == [b"\xff"]


def test_a_table_without_its_index_field_numbers_its_rows() -> None:
    frame = pd.DataFrame({"a": [1.5, 2.5]}, index=[10, 20])
    out = _document_pandas(pa.Table.from_pandas(frame).select(["a"]))

    assert out["a"].tolist() == [1.5, 2.5]
    assert out.index.tolist() == [0, 1]


@pytest.mark.parametrize(
    "values", [[1.5, 2.5], [1.0, 2.0], ["p", "q"]], ids=["float", "whole", "text"]
)
def test_a_replaced_column_is_read_by_its_own_type(values: list[Any]) -> None:
    """Arrow keeps the pandas type of the column that was replaced."""
    frame = pd.DataFrame({0: pd.array([1, 2], dtype="Int64")}, index=[10, 20])
    table = pa.Table.from_pandas(frame).set_column(0, "0", pa.array(values))
    out = _document_pandas(table)

    assert out[0].tolist() == values
    assert out[0].dtype == pd.Series(values).dtype
    assert out.index.tolist() == [10, 20]


@pytest.mark.parametrize(
    "dtype", ["datetime64[ns, UTC]", "timestamp[ns, tz=UTC][pyarrow]"]
)
def test_a_column_moved_to_another_time_zone_keeps_the_new_one(dtype: str) -> None:
    """Grouping by date gives different days in different time zones."""
    times = pd.DatetimeIndex(["2020-01-01 03:00"], tz="UTC")
    frame = pd.DataFrame({"at": pd.Series(times).astype(dtype)})  # pyrefly: ignore
    moved = pa.array(times.tz_convert("America/Denver"))
    out = _document_pandas(pa.Table.from_pandas(frame).set_column(0, "at", moved))

    assert [str(at) for at in out["at"]] == ["2019-12-31 20:00:00-07:00"]


@pytest.mark.parametrize(
    "replacement",
    [pa.array(["600", "601"], pa.large_string()), pa.array([600, 601])],
    ids=["text", "integers"],
)
def test_replaced_periods_are_not_read_as_periods(replacement: pa.Array) -> None:
    """A period is stored as an integer, so the stored type alone does not mark one."""
    frame = pd.DataFrame({"a": pd.period_range("2020-01", periods=2, freq="M")})
    out = _document_pandas(pa.Table.from_pandas(frame).set_column(0, "a", replacement))

    assert out["a"].tolist() == replacement.to_pylist()


@pytest.mark.parametrize("values", [[1.5], [2**60 + 1], ["p"], [True]])
def test_a_column_added_to_a_pandas_table_reaches_the_document(
    values: list[Any],
) -> None:
    table = pa.Table.from_pandas(pd.DataFrame({"a": ["x"]}, index=[10]))
    out = _document_pandas(table.append_column("b", pa.array(values)))

    assert out["b"].tolist() == values
    assert out.index.tolist() == [10]


@needs_worker
@pytest.mark.parametrize("described", [False, True], ids=["arrow", "replaced"])
def test_arrow_periods_reach_the_document_with_their_own_frequency(
    described: bool,
) -> None:
    """The pandas metadata is absent, or gives the months that the days replaced."""
    days = pa.array(pd.period_range("2020-01-30", periods=2, freq="D"))
    table = pa.table({"v": days})
    if described:
        months = pd.DataFrame({"v": pd.period_range("2020-01", periods=2, freq="M")})
        table = pa.Table.from_pandas(months).set_column(0, "v", days)
    outcome = knit(
        "```{python}\nprint(*commons.metrics(['n'])['v'])\n```\n",
        _FakeCommons(table),
    )

    assert outcome.errors == []
    assert "2020-01-30 2020-01-31" in "\n".join(outcome.html)


@pytest.mark.parametrize(
    "labels",
    [
        [0, 1],
        ["a", "b"],
        [("a", "x"), ("a", "y")],
        [pd.Timestamp("2020-01-01"), pd.NaT],
    ],
    ids=["numbers", "text", "levels", "dates"],
)
def test_adding_a_column_changes_no_other_label(labels: list[Any]) -> None:
    table = pa.Table.from_pandas(pd.DataFrame([[1.5, 2.5]], columns=pd.Index(labels)))
    out = _document_pandas(table.append_column("total", pa.array([4.0])))

    assert list(out.columns) == [*labels, "total"]
    assert out["total"].tolist() == [4.0]


@pytest.mark.filterwarnings("ignore:The DataFrame has")
def test_a_column_labelled_none_keeps_its_label() -> None:
    frame = pd.DataFrame([[1.5]], columns=pd.Index([None], dtype=object))

    assert list(_document_pandas(pa.Table.from_pandas(frame)).columns) == [None]


@needs_worker
@pytest.mark.parametrize(
    ("values", "shown"),
    [
        (pd.period_range("2020-01", periods=2, freq="M"), "2020-01 2020-02"),
        (pd.interval_range(0, 2), "(0, 1] (1, 2]"),
    ],
    ids=["period", "interval"],
)
def test_periods_and_intervals_reach_the_document_as_themselves(
    values: pd.Index, shown: str
) -> None:
    """Only a real session shows this: it starts without pandas' Arrow types."""
    outcome = knit(
        "```{python}\nt = commons.metrics(['n'])\n"
        "print('column', *t['v'])\nprint('index', *t.index)\n```\n",
        _FakeCommons(pd.DataFrame({"v": values}, index=values)),
    )

    assert outcome.errors == []
    page = "\n".join(outcome.html)
    assert f"column {shown}" in page
    assert f"index {shown}" in page


def test_an_integer_column_stays_exact_when_a_document_adds_a_null() -> None:
    """A join or reindex in a document can add nulls to a column that had none."""
    out = _document_pandas(pa.table({"n": [2**60 + 1]})).reindex([0, 1])

    assert out["n"].tolist() == [2**60 + 1, pd.NA]


class _UnhashableCommons:
    """A fake `commons` that defines equality, which leaves it unhashable."""

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _UnhashableCommons)

    __hash__ = None  # type: ignore[assignment]

    def run_sql(self, query: str, source: Any = None) -> int:
        return 1


def test_an_unhashable_commons_can_still_answer() -> None:
    """A commons subclass that defines equality must still serve documents."""
    assert resolve_artifact_input(_UnhashableCommons(), "run_sql", {"query": "x"}) == 1


def test_a_call_the_document_gave_up_on_never_starts() -> None:
    """A request cancelled while it waited its turn must not hold a connection."""
    release = threading.Event()
    started = threading.Event()
    calls: list[str] = []

    class _BlockingCommons:
        """A fake `commons` whose first query waits until released."""

        def run_sql(self, query: str, source: Any = None) -> int:
            calls.append(query)
            if query == "first":
                started.set()
                release.wait(10)
            return 1

    commons = _BlockingCommons()

    def resolve(method: str, arguments: Any) -> Any:
        return resolve_artifact_input(commons, method, arguments)

    async def scenario() -> None:
        first = asyncio.ensure_future(ask_host(resolve, "run_sql", {"query": "first"}))
        await asyncio.to_thread(started.wait, 10)
        second = asyncio.ensure_future(
            ask_host(resolve, "run_sql", {"query": "second"})
        )
        await asyncio.sleep(0.2)
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        release.set()
        assert await first == 1
        # The cancelled request's thread takes the lock, sees it was given
        # up, and returns without querying.
        await asyncio.sleep(0.5)

    asyncio.run(scenario())
    assert calls == ["first"]
