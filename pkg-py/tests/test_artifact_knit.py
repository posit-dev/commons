"""Documents knit in their own sandboxed session as they stream.

A document's numbers must come from code that runs when it renders, so each
test here runs real cells in a real worker, with `commons` calls answered by a
real Commons over DuckDB. What a reader sees is the HTML each piece becomes,
and what the model is told is the list of errors, so those are what the tests
check.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow as pa
import pytest

from commons import Commons, data_source
from commons._artifact_knit import (
    ArtifactRun,
    KnitOutcome,
    convert_divs,
    markdown_fragment_html,
    merge_code_folds,
    resolve_artifact_input,
)
from commons._execution._driver import Worker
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
def test_a_runs_outcome_is_announced_with_its_lock_free() -> None:
    """Whoever waits on a run may take a lock of its own that is held while it
    reads the run, so announcing the outcome under the run's lock deadlocks."""
    run = ArtifactRun(
        "report",
        "Report",
        resolve=lambda m, a: None,
        notify=Recorder(),
        worker=quick_worker,
    )
    free: list[bool] = []

    def check(_: Any) -> None:
        def take() -> None:
            taken = run.sending.acquire(timeout=5)
            if taken:
                run.sending.release()
            free.append(taken)

        other = threading.Thread(target=take)
        other.start()
        other.join()

    try:
        # The cell is still running when the callback is added, so the
        # callback runs from the run's own completion.
        outcome = run.finish("```{python}\n1 + 1\n```\n")
        outcome.add_done_callback(check)
        outcome.result(timeout=60)
        for _ in range(100):
            if free:
                break
            threading.Event().wait(0.1)
    finally:
        run.close()
    assert free == [True]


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
        _ValueCommons(frame),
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
        _ValueCommons(value),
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


def test_navigation_tags_are_removed_from_the_page() -> None:
    html = markdown_fragment_html(
        '<meta http-equiv="refresh" content="0;url=https://example.com">\n\n'
        '<base href="https://example.com/">\n\n'
        '<form action="https://example.com"><input name="q"></form>\n'
    )
    assert "<meta" not in html
    assert "<base" not in html
    assert "<form" not in html
    assert '<input name="q">' in html


def test_a_navigation_tag_split_by_another_cannot_rejoin() -> None:
    """Removing the inner tag must not leave a working outer one behind."""
    html = markdown_fragment_html(
        '<div><me<meta>ta http-equiv="refresh" content="0;url=https://x/"></div>\n'
    )
    assert "<meta" not in html.lower()


def test_callouts_keep_their_markdown() -> None:
    html = markdown_fragment_html(
        convert_divs('::: {.callout-warning title="Careful"}\nSmall **samples**.\n:::')
    )
    assert '<div class="callout callout-warning">' in html
    assert '<p class="callout-title">Careful</p>' in html
    assert "<strong>samples</strong>" in html


def test_a_callout_shown_in_a_code_fence_stays_literal() -> None:
    """A document that shows callout syntax as an example must display the source."""
    html = markdown_fragment_html(
        convert_divs("```markdown\n::: {.callout-note}\nHi.\n:::\n```")
    )
    assert "<div" not in html
    assert "::: {.callout-note}" in html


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
        resolve_artifact_input(_ValueCommons([third]), "metrics", {})


@pytest.mark.parametrize("shape", [(), (1,)])
def test_a_numpy_array_is_refused_rather_than_unwrapped(shape: tuple[int, ...]) -> None:
    import numpy as np

    with pytest.raises(ValueError, match="neither a table nor a value"):
        resolve_artifact_input(_ValueCommons(np.full(shape, 3)), "metrics", {})


def test_a_decimal_with_more_digits_than_json_allows_is_refused() -> None:
    from decimal import Decimal

    with pytest.raises(ValueError, match="neither a table nor a value"):
        resolve_artifact_input(_ValueCommons(Decimal("1e1000000000")), "metrics", {})


def test_a_numpy_date_is_refused_rather_than_made_a_number() -> None:
    import numpy as np

    with pytest.raises(ValueError, match="neither a table nor a value"):
        resolve_artifact_input(
            _ValueCommons(np.datetime64("2026-01-01T00:00:00.000000000")),
            "metrics",
            {},
        )


def test_an_answer_is_refused_only_when_its_reply_passes_the_channel_limit() -> None:
    from commons._execution._protocol import STREAM_LIMIT

    # Larger than half the limit, which still fits.
    fits = "x" * (STREAM_LIMIT * 3 // 5)
    assert resolve_artifact_input(_ValueCommons(fits), "metrics", {}) == fits
    with pytest.raises(ValueError, match="can't be sent"):
        resolve_artifact_input(_ValueCommons("x" * STREAM_LIMIT), "metrics", {})


def test_a_decimal_keeps_its_sign_infinity_and_every_digit() -> None:
    import math
    from decimal import Decimal

    value = resolve_artifact_input(
        _ValueCommons(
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


class _ValueCommons:
    """A `commons` whose metrics answer with a fixed value."""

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


def test_the_prose_cache_keeps_only_the_latest_renderings() -> None:
    run = ArtifactRun("report", "Report", resolve=lambda m, a: None, notify=Recorder())
    words = ""
    for word in ["One", "two", "three", "four"]:
        words += f" {word}"
        run.update(f"First.\n\nSecond{words}", complete=False)
    run.cancel()
    assert len(run._cache) == 2
