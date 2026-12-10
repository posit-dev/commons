"""Finding a shared plot or table in the turns, and the code that remakes it.

A shared copy shows the code behind its output, so a reader can run it
against the app's ``commons``. Code that leaves out a step it depends on,
or keeps one that failed, does not run.
"""

from __future__ import annotations

import re
from typing import Any

import pytest
from chatlas import AssistantTurn, UserTurn
from chatlas.types import ContentText, ContentToolRequest, ContentToolResult

from commons._share_code import plot_code_title, share_output_find
from commons._share_markup import share_wrap


def request(id: str, name: str, arguments: dict[str, Any]) -> ContentToolRequest:
    return ContentToolRequest(id=id, name=name, arguments=arguments)


def result(
    req: ContentToolRequest, value: Any, html: str | None = None
) -> ContentToolResult:
    return ContentToolResult(
        value=value, request=req, extra={"display": {"html": html}}
    )


def tool_turns(*pairs: tuple[ContentToolRequest, ContentToolResult]) -> list[Any]:
    return [
        UserTurn([ContentText(text="Plot revenue by region.")]),
        AssistantTurn([req for req, _ in pairs]),
        UserTurn([res for _, res in pairs]),
    ]


def share_id(html: str) -> str:
    match = re.search(r"[0-9a-f]{16}", html)
    assert match is not None
    return match.group(0)


def test_a_plots_code_keeps_only_the_earlier_code_it_depends_on() -> None:
    sql = request("a", "run_sql", {"sql": "SELECT region, revenue FROM sales"})
    measure = request(
        "b", "call_measure", {"name": "orders", "arguments": '{"region":"EMEA"}'}
    )
    setup = request(
        "c",
        "run_python",
        {"code": "import pandas as pd\nby_region = r1.groupby('region').size()"},
    )
    unrelated = request("d", "run_python", {"code": "x = 1\nx + 1"})
    failed = request("e", "run_python", {"code": "by_region = 1 / 0"})
    plot = request(
        "f",
        "run_python",
        {"code": "import matplotlib.pyplot as plt\nby_region.plot.bar()"},
    )
    plot_html = share_wrap('<img src="data:image/png;base64,AA">', "figure")
    turns = tool_turns(
        (sql, result(sql, "Available to `run_python` as `r1`.\nschema")),
        (measure, result(measure, "6\n\nAvailable to `run_python` as `r2`.")),
        (setup, result(setup, "(The code ran but produced no output.)")),
        (unrelated, result(unrelated, "2")),
        (
            failed,
            result(failed, "Traceback (most recent call last):\nZeroDivisionError"),
        ),
        (plot, result(plot, [], html=plot_html)),
    )

    found = share_output_find(turns, share_id(plot_html))

    assert found is not None
    assert found.kind == "figure"
    assert found.question == "Plot revenue by region."
    assert found.html == '<img src="data:image/png;base64,AA">'
    assert found.code == (
        # Neither import is used by the code that is kept.
        "r1 = commons.run_sql(query='SELECT region, revenue FROM sales').to_pandas()\n\n"
        "by_region = r1.groupby('region').size()\n\n"
        "by_region.plot.bar()"
    )


def test_a_table_from_a_trusted_call_or_sql_is_that_call() -> None:
    def code(name: str, arguments: dict[str, Any]) -> str | None:
        html = share_wrap("<table></table>", "table")
        req = request("a", name, arguments)
        found = share_output_find(
            tool_turns((req, result(req, "1", html))), share_id(html)
        )
        assert found is not None
        return found.code

    assert (
        code(
            "call_measure",
            {"name": "orders", "arguments": '{"region":"EMEA","year":2026}'},
        )
        == "commons.measure(name='orders', arguments={'region': 'EMEA', 'year': 2026})"
    )
    assert code("call_measure", {"name": "orders", "arguments": "{}"}) == (
        "commons.measure(name='orders')"
    )
    assert code(
        "call_metrics",
        {
            "metrics": ["revenue"],
            "dimensions": ["region", "year"],
            "where": [{"column": "year", "op": ">=", "value": 2025}],
            "source": None,
        },
    ) == (
        "commons.metrics(\n"
        "    metrics=['revenue'],\n"
        "    dimensions=['region', 'year'],\n"
        "    where=[['year', '>=', 2025]],\n"
        ")"
    )
    assert code("run_sql", {"sql": "SELECT *\nFROM sales", "source": "warehouse"}) == (
        'commons.run_sql(query=r"""SELECT *\nFROM sales""", source=\'warehouse\')'
    )


def test_assignments_are_found_where_code_makes_them_but_not_in_functions() -> None:
    from commons._share_code import _chunk

    chunk = _chunk(
        "a = 1\n"
        "b['x'] = 2\n"
        "c.attr = 3\n"
        "def f():\n    inner = 2\n"
        "for d in range(3):\n    pass\n"
        "e, (g, h) = 1, (2, 3)\n"
        "from os import path\n"
    )

    assert chunk is not None
    assert chunk.defs == {"a", "b", "c", "f", "d", "e", "g", "h"}
    assert chunk.imports == [("from os import path", {"path"})]
    assert "import" not in chunk.body


def test_an_id_that_is_not_in_the_turns_finds_nothing() -> None:
    assert share_output_find(tool_turns(), "abc123") is None
    assert share_output_find(tool_turns(), "<script>") is None


def test_a_plot_or_table_has_its_own_title_when_it_sets_one() -> None:
    assert plot_code_title(
        "ax.set_title('Species by site')\nax.set_xlabel('Site')"
    ) == ("Species by site")
    assert (
        plot_code_title("p = ggplot(d) + labs(title='Richness', x='Site')")
        == "Richness"
    )
    assert plot_code_title("plt.suptitle(label='Counts')") == "Counts"
    assert plot_code_title("plt.title(my_title)") is None
    assert plot_code_title("not Python (") is None
    assert plot_code_title("ax1.set_title('A')\nax2.set_title('B')") is None

    html = share_wrap("<table></table>", "table", "Counts <b>&</b> rates\n by site")
    req = request("a", "run_sql", {"sql": "SELECT 1"})
    found = share_output_find(tool_turns((req, result(req, "1", html))), share_id(html))

    assert found is not None
    assert found.title == "Counts & rates by site"


def test_a_queried_table_is_offered_for_sharing_with_its_query() -> None:
    import pandas as pd

    from commons import data_source
    from commons._tools import ToolContext, build_commons_tools

    tools = build_commons_tools(
        ToolContext(sources={"db": data_source(sales=pd.DataFrame({"n": [1, 2]}))})
    )
    run_sql = next(tool for tool in tools if tool.name == "run_sql")
    req = request("a", "run_sql", {"sql": "SELECT n FROM sales"})
    res = run_sql.func(sql="SELECT n FROM sales")
    assert isinstance(res, ContentToolResult)
    res.request = req
    markdown = res.extra["display"]["markdown"]

    # The query shows above the table, which keeps the wrapper the browser
    # offers a share button for.
    assert markdown.startswith("```sql\nSELECT n FROM sales\n```\n\n")
    found = share_output_find(tool_turns((req, res)), share_id(markdown))
    assert found is not None
    assert found.kind == "table"
    assert "<td>2</td>" in found.html
    assert found.code == "commons.run_sql(query='SELECT n FROM sales')"


def test_each_plot_python_draws_is_offered_for_sharing() -> None:
    from commons._execution._protocol import Plot
    from commons._run_python import _display_html

    png = b"\x89PNG\r\n\x1a\n" + b"\0" * 8 + (2).to_bytes(4, "big") * 2
    html = str(
        _display_html("ax.set_title('Counts')", [Plot(png=png, display_png=png)] * 2)
    )

    assert html.count('data-commons-share-kind="figure"') == 2
    assert html.count('data-commons-share-title="Counts"') == 2


def test_a_plot_keeps_earlier_code_that_changes_its_data_in_place() -> None:
    make = request(
        "a",
        "run_python",
        {"code": "import pandas as pd; df = pd.DataFrame({'n': [1, None]})"},
    )
    clean = request("b", "run_python", {"code": "df.dropna(inplace=True)"})
    other = request(
        "c", "run_python", {"code": "import matplotlib.pyplot as plt\nplt.close('all')"}
    )
    plot = request("d", "run_python", {"code": "df.plot()"})
    plot_html = share_wrap("<img>", "figure")
    turns = tool_turns(
        (make, result(make, "")),
        (clean, result(clean, "")),
        (other, result(other, "")),
        (plot, result(plot, [], html=plot_html)),
    )

    found = share_output_find(turns, share_id(plot_html))

    # The module's own calls change nothing the plot uses.
    assert found is not None
    assert found.code == (
        "import pandas as pd\n\n"
        "df = pd.DataFrame({'n': [1, None]})\n\n"
        "df.dropna(inplace=True)\n\n"
        "df.plot()"
    )


def found_code(*codes: str, results: dict[int, str] | None = None) -> str | None:
    """The shared code for a plot drawn by the last of ``codes``."""
    reqs = [
        request(str(i), "run_python", {"code": code}) for i, code in enumerate(codes)
    ]
    plot_html = share_wrap("<img>", "figure")
    pairs = [
        (req, result(req, (results or {}).get(i, "")))
        for i, req in enumerate(reqs[:-1])
    ]
    pairs.append((reqs[-1], result(reqs[-1], [], html=plot_html)))
    found = share_output_find(tool_turns(*pairs), share_id(plot_html))
    assert found is not None
    return found.code


def test_an_augmented_assignment_keeps_the_code_that_made_the_value() -> None:
    assert found_code("df = make()", "df += 1", "df.plot()") == (
        "df = make()\n\ndf += 1\n\ndf.plot()"
    )


def test_a_call_that_only_reads_its_object_is_not_a_change() -> None:
    # The earlier plot drew on a figure the worker closed after it.
    assert found_code("df = make()", "df.plot()", "df.plot()") == (
        "df = make()\n\ndf.plot()"
    )


def test_a_change_inside_a_condition_is_kept() -> None:
    code = found_code(
        "df = make()", "if df.empty:\n    df.fillna(0, inplace=True)", "df.plot()"
    )
    assert code == (
        "df = make()\n\nif df.empty:\n    df.fillna(0, inplace=True)\n\ndf.plot()"
    )


def test_a_name_the_plot_makes_itself_needs_no_earlier_code() -> None:
    assert found_code("df = make()", "df = other()\ndf.plot()") == (
        "df = other()\ndf.plot()"
    )


def test_a_method_called_on_its_own_line_changes_its_object() -> None:
    assert found_code(
        "values = {1, 2, 3}", "values.difference_update({3})", "plt.plot(values)"
    ) == ("values = {1, 2, 3}\n\nvalues.difference_update({3})\n\nplt.plot(values)")


def test_a_name_set_only_in_a_branch_still_needs_the_earlier_value() -> None:
    assert found_code("df = make()", "if flag:\n    df = other()\ndf.plot()") == (
        "df = make()\n\nif flag:\n    df = other()\ndf.plot()"
    )


def test_a_name_set_in_a_branch_inside_a_block_still_needs_the_earlier_value() -> None:
    plot = "with ctx():\n    if flag:\n        df = [2]\nplt.plot(df)"
    assert found_code("df = [1]", plot) == f"df = [1]\n\n{plot}"


def test_a_method_that_writes_out_its_object_is_not_a_change() -> None:
    assert found_code("df = make()", "df.to_csv('preview.csv')", "df.plot()") == (
        "df = make()\n\ndf.plot()"
    )


def test_a_frame_written_to_a_file_is_not_a_change() -> None:
    assert found_code("df = make()", "df.write_csv('e.csv')", "df.plot()") == (
        "df = make()\n\ndf.plot()"
    )


def test_an_earlier_plot_of_the_data_is_not_a_change() -> None:
    assert found_code("df = make()", "df.plot.bar()", "df.plot.hist()") == (
        "df = make()\n\ndf.plot.hist()"
    )
    assert found_code("df = make()", "df.hist()", "df.plot()") == (
        "df = make()\n\ndf.plot()"
    )


def test_a_change_to_a_field_named_like_a_plot_is_a_change() -> None:
    changed = "record.hist.difference_update({3})"
    assert found_code("record = make()", changed, "plt.plot(record.hist)") == (
        f"record = make()\n\n{changed}\n\nplt.plot(record.hist)"
    )


def test_a_change_to_a_name_the_call_remade_needs_no_earlier_value() -> None:
    remade = "r1 = pd.DataFrame({'n': [1, None]})\nr1.dropna(inplace=True)"
    assert found_code("r1 = load()", remade, "r1.plot()") == (f"{remade}\n\nr1.plot()")


def test_a_function_redefined_in_a_branch_is_kept() -> None:
    code = found_code(
        "def values():\n    return [1]",
        "if flag:\n    def values():\n        return [2]",
        "plt.plot(values())",
    )
    assert code == (
        "def values():\n    return [1]\n\n"
        "if flag:\n    def values():\n        return [2]\n\nplt.plot(values())"
    )


def test_a_write_to_a_buffer_is_a_change() -> None:
    assert (
        found_code(
            "buffer = io.StringIO()", "buffer.write('1,2')", "plt.plot(read(buffer))"
        )
        == "buffer = io.StringIO()\n\nbuffer.write('1,2')\n\nplt.plot(read(buffer))"
    )


def test_a_write_whose_result_is_kept_is_a_change() -> None:
    code = found_code(
        "buffer = io.StringIO()", "n = buffer.write('1,2')", "plt.plot(read(buffer))"
    )
    assert code == (
        "buffer = io.StringIO()\n\nn = buffer.write('1,2')\n\nplt.plot(read(buffer))"
    )


def test_an_augmented_assignment_in_the_plot_needs_the_earlier_value() -> None:
    assert found_code("counter = 0", "counter += 1\nplt.plot([counter])") == (
        "counter = 0\n\ncounter += 1\nplt.plot([counter])"
    )


def test_future_and_star_imports_are_kept_first() -> None:
    code = found_code(
        "from math import *\nx = pi",
        "from __future__ import annotations\nplt.plot([x])",
    )
    assert code == (
        "from __future__ import annotations\nfrom math import *\n\n"
        "x = pi\n\nplt.plot([x])"
    )


def test_a_decorated_function_keeps_its_decorator_beside_an_import() -> None:
    code = found_code(
        "import numpy as np; x = 1\n@np.vectorize\ndef f(v):\n    return v", "f(x)"
    )
    assert (
        code
        == "import numpy as np\n\nx = 1\n@np.vectorize\ndef f(v):\n    return v\n\nf(x)"
    )


HANDLE_ARGUMENTS: dict[str, dict[str, Any]] = {
    "run_sql": {"sql": "SELECT 1"},
    "call_measure": {"name": "m"},
    "call_metrics": {"metrics": ["revenue"]},
}

HANDLE = "Available to `run_python` as `r1`."
CAPPED = f"{HANDLE} Only the first 10,000 rows are stored."


def handle_code(name: str, text: str, html: str = "") -> str | None:
    """The shared code for a plot of `r1`, which a ``name`` call made."""
    source = request("a", name, HANDLE_ARGUMENTS[name])
    plot = request("b", "run_python", {"code": "r1.plot()"})
    plot_html = share_wrap("<img>", "figure")
    turns = tool_turns(
        (source, result(source, text, html=html)),
        (plot, result(plot, [], html=plot_html)),
    )
    found = share_output_find(turns, share_id(plot_html))
    assert found is not None
    return found.code


def test_a_handle_keeps_the_rows_and_the_data_the_call_gave_run_python() -> None:
    assert handle_code("run_sql", CAPPED) == (
        "r1 = commons.run_sql(query='SELECT 1').slice(0, 10000).to_pandas()\n\n"
        "r1.plot()"
    )
    gt = '<div class="commons-measure-gt-table"></div>'
    assert handle_code("call_measure", HANDLE, gt) == (
        "r1 = commons.measure(name='m')._tbl_data\n\nr1.plot()"
    )
    plot = '<img class="commons-measure-plot">'
    assert handle_code("call_measure", HANDLE, plot) == (
        "r1 = commons.measure(name='m').data\n\nr1.plot()"
    )
    assert handle_code("call_metrics", HANDLE) == (
        "r1 = commons.metrics(metrics=['revenue']).to_pandas()\n\nr1.plot()"
    )


def test_query_rows_are_built_as_the_frame_library_run_python_has(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without pandas, rows reach `run_python` as a polars frame or a pyarrow Table.

    The shared code has to build the same kind of value, or a method the plot
    code calls on it may not exist.
    """
    import commons._share_code

    monkeypatch.setattr(commons._share_code, "_rows_library", lambda: "polars")
    assert handle_code("run_sql", CAPPED) == (
        "import polars\n\n"
        "r1 = polars.from_arrow(commons.run_sql(query='SELECT 1').slice(0, 10000))\n\n"
        "r1.plot()"
    )
    monkeypatch.setattr(commons._share_code, "_rows_library", lambda: None)
    assert handle_code("run_sql", CAPPED) == (
        "r1 = commons.run_sql(query='SELECT 1').slice(0, 10000)\n\nr1.plot()"
    )


def test_query_rows_become_a_shareable_table() -> None:
    """Rows from a query also have columns, and must still show as a table to share.

    A `run_sql`, `call_metrics`, or `call_calculation` card gets its rows this way,
    so a viewer could not share any queried table if they were read as a frame.
    """
    from commons._backends import Rows
    from commons._display import value_html

    html = str(value_html(Rows(["n"], [(1,), (2,)]), from_query=True))

    assert 'data-commons-share-kind="table"' in html
    assert "<td>2</td>" in html


def test_a_shared_output_answers_the_question_asked_just_before_it() -> None:
    first = request("a", "run_sql", {"sql": "SELECT 1"})
    second = request("b", "run_sql", {"sql": "SELECT 2"})
    first_html = share_wrap("<table></table>", "table")
    second_html = share_wrap("<table></table>", "table")
    turns = [
        UserTurn([ContentText(text="Count the orders.")]),
        AssistantTurn([first]),
        UserTurn([result(first, "1", first_html)]),
        AssistantTurn([ContentText(text="There is one.")]),
        UserTurn([ContentText(text="Now count the returns.")]),
        AssistantTurn([second]),
        UserTurn([result(second, "2", second_html)]),
    ]

    found = share_output_find(turns, share_id(second_html))

    assert found is not None
    assert found.question == "Now count the returns."


def test_earlier_code_that_failed_is_left_out() -> None:
    """A step that stopped part way may not have done what later code needs."""
    assert found_code(
        "df = make()", "df = broken()", "df.plot()", results={1: "Error: boom"}
    ) == ("df = make()\n\ndf.plot()")

    make = request("a", "run_python", {"code": "df = make()"})
    broken = request("b", "run_python", {"code": "df = broken()"})
    plot = request("c", "run_python", {"code": "df.plot()"})
    plot_html = share_wrap("<img>", "figure")
    failed = ContentToolResult(value="", error=RuntimeError("boom"), request=broken)
    turns = tool_turns(
        (make, result(make, "")),
        (broken, failed),
        (plot, result(plot, [], html=plot_html)),
    )

    found = share_output_find(turns, share_id(plot_html))

    assert found is not None
    assert found.code == "df = make()\n\ndf.plot()"


def test_a_change_made_while_reading_a_value_is_kept() -> None:
    assert found_code("items = [1, 2]", "last = items.pop()", "plt.plot(items)") == (
        "items = [1, 2]\n\nlast = items.pop()\n\nplt.plot(items)"
    )


def test_a_change_inside_a_function_that_is_never_called_is_left_out() -> None:
    assert found_code(
        "df = make()", "def clean():\n    df.dropna(inplace=True)", "df.plot()"
    ) == ("df = make()\n\ndf.plot()")


def test_an_id_with_pattern_characters_finds_nothing() -> None:
    """Only a share id is looked up, even when a result's markup names another."""
    html = (
        '<!--commons-share:.*--><div data-commons-share=".*" '
        'data-commons-share-kind="table"></div><!--/commons-share:.*-->'
    )
    req = request("a", "run_sql", {"sql": "SELECT 1"})
    turns = tool_turns((req, result(req, "1", html)))

    assert share_output_find(turns, ".*") is None


def test_a_query_that_cannot_be_a_raw_string_is_still_written_exactly() -> None:
    import ast

    def query(sql: str) -> str:
        html = share_wrap("<table></table>", "table")
        req = request("a", "run_sql", {"sql": sql})
        found = share_output_find(
            tool_turns((req, result(req, "1", html))), share_id(html)
        )
        assert found is not None and found.code is not None
        call = ast.parse(found.code).body[0]
        assert isinstance(call, ast.Expr) and isinstance(call.value, ast.Call)
        return ast.literal_eval(call.value.keywords[0].value)

    for sql in (
        'SELECT """x"""\nFROM t',
        'SELECT *\nFROM t WHERE name = "x"',
        "SELECT *\nFROM t -- ends in a backslash \\",
    ):
        assert query(sql) == sql


def test_a_plot_whose_code_does_not_parse_shares_that_code_as_it_is() -> None:
    assert found_code("df = make()", "df.plot(") == "df.plot("
