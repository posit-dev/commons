"""Knitting a document as it streams, a piece at a time.

Each Python cell runs in the document's own sandboxed session as soon as its
closing fence arrives, and each inline expression as soon as its closing
backtick does. The view is the knitted Markdown, converted to HTML a piece at
a time, while the saved source stays a Quarto document.

`quarto render` can't show results until the whole document has arrived, and
it takes seconds to start, so the view is commons' rendering of the knitted
Markdown rather than Quarto's HTML. pkg-r/R/artifact-knit.R knits R
documents under the same contract; tests/shared/artifact-segment.json pins
how both split a document into pieces and code units.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import concurrent.futures
import contextvars
import html
import json
import numbers
import re
import sys
import threading
import weakref
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from importlib import resources
from typing import Any

from markdown_it import MarkdownIt
from mdit_py_plugins.footnote import footnote_plugin

from ._artifacts import (
    ArtifactInvalid,
    split_artifact_source,
    validate_artifact_frontmatter,
)
from ._execution._backend import Network
from ._execution._driver import Failure, Worker
from ._execution._protocol import (
    STREAM_LIMIT,
    Error,
    OpaqueValue,
    Plot,
    Result,
    Text,
    _deduplicated_columns,
    encode_value,
)
from ._execution._thread import WorkerThread
from ._measure_results import _is_instance
from ._rows import render_value

__all__ = [
    "ARTIFACT_COMMONS_METHODS",
    "INLINE_PATTERN",
    "ArtifactRun",
    "KnitOutcome",
    "artifact_document_html",
    "artifact_units",
    "ask_host",
    "markdown_fragment_html",
    "merge_code_folds",
    "resolve_artifact_input",
    "segment_artifact_body",
    "unclosed_cell",
]

# The engine whose cells run here. Cells in any other engine show an error.
ENGINE = "python"

# Quarto's inline expression for a non-R engine: `{python} expr`.
INLINE_PATTERN = re.compile(r"`\{python\} ([^`]+)`")
CELL_OPEN = re.compile(r"^(`{3,})[ \t]*\{([A-Za-z][A-Za-z0-9_]*)([^}]*)\}[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_DIV_OPEN = re.compile(r"^:{3,}[ \t]*\S")
_DIV_CLOSE = re.compile(r"^:{3,}[ \t]*$")
_LABEL_OPTION = re.compile(r"^#\|[ \t]*label:")

# The `commons` methods a document may call, which are the trusted
# calculations and SQL.
ARTIFACT_COMMONS_METHODS = ("measure", "metrics", "calculation", "run_sql")

# Matches the fold that `_cell_markdown` writes, so `merge_code_folds` can
# join adjacent ones.
CODE_FOLD = '<details class="commons-code"><summary>Code</summary>'

# The most rows a table in a document shows.
TABLE_ROWS = 50

PENDING_INLINE = '<span class="commons-pending">…</span>'

# The document's `commons`. Each method asks the host to run the call on the
# real object, which holds the connections this session must not.
KNIT_INIT = '''
def _commons_call(method, arguments):
    value = _host_request(method, arguments)
    # A table arrives as Arrow or polars; documents work with pandas where it
    # exists.
    if hasattr(value, "to_pandas"):
        try:
            import pandas
        except ImportError:
            return value
        return _as_pandas(value, pandas)
    return value


def _as_pandas(value, pandas):
    """``value`` as a pandas frame, with every integer column and index exact.

    Integers become pandas' nullable types, since a plain integer column
    with a null becomes floats, which round large values.
    """
    import contextlib
    import json

    import pyarrow

    table = value if isinstance(value, pyarrow.Table) else value.to_arrow()
    if any(b"ARROW:extension:name" in (f.metadata or {}) for f in table.schema):
        # The table was read before pandas registered its period and interval
        # types, which converting any period does. Read again, it has them.
        pyarrow.array(pandas.array([], dtype="period[D]"))
        sink = pyarrow.BufferOutputStream()
        with pyarrow.ipc.new_stream(sink, table.schema) as writer:
            writer.write_table(table)
        table = pyarrow.ipc.open_stream(sink.getvalue()).read_all()
    nullable = {
        pyarrow.int8(): pandas.Int8Dtype(),
        pyarrow.int16(): pandas.Int16Dtype(),
        pyarrow.int32(): pandas.Int32Dtype(),
        pyarrow.int64(): pandas.Int64Dtype(),
        pyarrow.uint8(): pandas.UInt8Dtype(),
        pyarrow.uint16(): pandas.UInt16Dtype(),
        pyarrow.uint32(): pandas.UInt32Dtype(),
        pyarrow.uint64(): pandas.UInt64Dtype(),
    }
    # Arrow matches types, labels and the index to fields by name, and fields
    # can share one, so each field is named by its position first.
    names = table.column_names
    metadata = table.schema.pandas_metadata
    table = table.rename_columns([str(i) for i in range(len(names))])
    if not metadata:
        frame = table.to_pandas(types_mapper=nullable.get)
        frame.columns = names
        return frame

    described = {}
    for column in metadata["columns"]:
        field = column.get("field_name", column["name"])
        described.setdefault(field, []).append(column)
    # A range has no field. An index that shares its name with another field
    # stays a column, since the table does not record which field is which.
    index = [
        entry
        for entry in metadata["index_columns"]
        if not isinstance(entry, str)
        or (names.count(entry) == 1 and len(described[entry]) == 1)
    ]
    dtypes = dict(nullable)
    # Arrow converts every label to the type of the pandas labels. A field with
    # no pandas label borrows one, and gets its own name after the conversion.
    labels = [
        found[0]["name"]
        for name, found in described.items()
        if name not in metadata["index_columns"] or len(found) > 1
    ]
    unlabelled = {}
    columns = []
    for i, name in enumerate(names):
        plain = {"name": name, "pandas_type": "object", "numpy_type": "object"}
        column = dict(described.get(name, [plain])[0])
        index_only = name in metadata["index_columns"] and len(described[name]) == 1
        if name not in described or (index_only and name not in index):
            unlabelled[i] = name
            column["name"] = labels[0] if labels else name
        kept = _stored_type(column["numpy_type"], pandas)
        actual = table.field(i).type
        if isinstance(actual, pyarrow.BaseExtensionType):
            # Arrow restores an index of this type only when told its dtype.
            with contextlib.suppress(NotImplementedError):
                dtypes[actual] = actual.to_pandas_dtype()
        if actual != kept and not (_is_text(actual) and _is_text(kept)):
            # The column was added or replaced after the table left pandas.
            column["numpy_type"] = "object"
        # The field's own type gives its time zone, which "metadata" may not.
        columns.append({**column, "field_name": str(i), "metadata": None})
    data = [i for i, name in enumerate(names) if name not in index]
    index = [
        str(names.index(entry)) if isinstance(entry, str) else entry for entry in index
    ]
    metadata = {**metadata, "columns": columns, "index_columns": index}
    if not labels:
        metadata["column_indexes"] = []
    frame = table.replace_schema_metadata({"pandas": json.dumps(metadata)}).to_pandas(
        types_mapper=dtypes.get
    )
    if unlabelled:
        frame.columns = pandas.Index(
            [unlabelled.get(i, label) for i, label in zip(data, frame.columns)],
            name=frame.columns.name,
        )
    return frame


def _stored_type(dtype, pandas):
    """The Arrow type that pandas stores ``dtype`` as, or None if it has none."""
    import pyarrow

    try:
        return pyarrow.array(pandas.array([], dtype=dtype)).type
    except (TypeError, ValueError, NotImplementedError):
        return None


def _is_text(type_):
    import pyarrow

    return type_ is not None and (
        pyarrow.types.is_string(type_)
        or pyarrow.types.is_large_string(type_)
        or pyarrow.types.is_string_view(type_)
    )


class _CommonsProxy:
    """The host's trusted calculations and SQL, answered by the host."""

    def measure(self, name, arguments=None):
        return _commons_call(
            "measure", {"name": name, "arguments": arguments or {}}
        )

    def metrics(
        self,
        metrics,
        dimensions=None,
        filters=None,
        where=None,
        arguments=None,
        source=None,
    ):
        return _commons_call(
            "metrics",
            {
                "metrics": metrics,
                "dimensions": dimensions,
                "filters": filters,
                "where": where,
                "arguments": arguments or {},
                "source": source,
            },
        )

    def calculation(self, name, arguments=None, source=None):
        return _commons_call(
            "calculation",
            {"name": name, "arguments": arguments or {}, "source": source},
        )

    def run_sql(self, query, source=None):
        return _commons_call("run_sql", {"query": query, "source": source})

    def __repr__(self):
        return "<commons>"


commons = _CommonsProxy()
del _CommonsProxy
'''


# --- segmentation -------------------------------------------------------------


def segment_artifact_body(body: str, complete: bool = True) -> list[dict[str, Any]]:
    """Split ``body`` into prose blocks and cells.

    Prose blocks are separated by blank lines, keeping fenced code and
    ``:::`` divs whole. A piece is complete once what follows it has
    arrived; only the last piece of an unfinished stream is not.
    """
    lines = body.split("\n")
    n = len(lines)
    ends_line = complete or body.endswith("\n")

    def line_done(i: int) -> bool:
        return i < n - 1 or ends_line

    pieces: list[dict[str, Any]] = []
    prose: list[str] = []
    fence: str | None = None
    divs = 0

    def flush(done: bool) -> None:
        if any(line.strip() for line in prose):
            pieces.append({"kind": "prose", "text": "\n".join(prose), "complete": done})
        prose.clear()

    i = 0
    while i < n:
        line = lines[i]
        open_ = CELL_OPEN.match(line)
        if open_ and fence is None and line_done(i):
            flush(True)
            close = re.compile(f"^`{{{len(open_.group(1))},}}[ \t]*$")
            j = i + 1
            while j < n and not (close.match(lines[j]) and line_done(j)):
                j += 1
            cell_lines = lines[i : min(j, n - 1) + 1]
            pieces.append(
                {
                    "kind": "cell",
                    "text": "\n".join(cell_lines),
                    "engine": open_.group(2),
                    "label": cell_label(open_.group(3), cell_lines),
                    "complete": j < n,
                }
            )
            i = j + 1
            continue
        before = fence
        fence = fence_after(line, fence)
        if before is None and fence is None:
            if _DIV_OPEN.match(line):
                divs += 1
            elif _DIV_CLOSE.match(line):
                divs = max(0, divs - 1)
        if not line.strip() and fence is None and divs == 0:
            flush(line_done(i))
        else:
            prose.append(line)
        i += 1
    flush(complete)
    return pieces


def cell_label(header: str, lines: Sequence[str]) -> str | None:
    """A cell's label, from its header or its ``#| label:`` option."""
    label = header.split(",", 1)[0].strip()
    if label and "=" not in label:
        return label
    for line in lines:
        if _LABEL_OPTION.match(line):
            return _LABEL_OPTION.sub("", line, count=1).strip()
    return None


def fence_after(line: str, fence: str | None) -> str | None:
    """The fence open after ``line``, given ``fence``, the one open before it.

    A fence closes only on the same character, at least as long as the run
    that opened it, with nothing after it.
    """
    match = _FENCE.match(line)
    if match is None:
        return fence
    run, rest = match.group(1), match.group(2)
    if fence is None:
        return None if run[0] == "`" and "`" in rest else run
    if run[0] == fence[0] and len(run) >= len(fence) and not rest.strip():
        return None
    return fence


def fenced_lines(lines: Sequence[str]) -> list[bool]:
    """Whether each line is part of fenced code, its fences included."""
    out = []
    fence: str | None = None
    for line in lines:
        before = fence
        fence = fence_after(line, fence)
        out.append(before is not None or fence is not None)
    return out


def inline_matches(text: str) -> list[re.Match[str]]:
    """The inline expressions in prose ``text`` outside fenced code.

    Each run of lines outside a fence is searched on its own, so an
    expression can neither start in fenced code nor reach into it.
    """
    lines = text.split("\n")
    regions: list[tuple[int, int]] = []
    start = 0
    for line, fenced in zip(lines, fenced_lines(lines)):
        end = start + len(line)
        if not fenced:
            if regions and regions[-1][1] == start - 1:
                regions[-1] = (regions[-1][0], end)
            else:
                regions.append((start, end))
        start = end + 1
    return [
        match
        for first, last in regions
        for match in INLINE_PATTERN.finditer(text, first, last)
    ]


def artifact_units(pieces: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The code units, cells and inline expressions, in document order.

    Units run in order, so the sequence stops at the first cell that
    hasn't finished arriving.
    """
    units: list[dict[str, Any]] = []
    ordinal = 0
    for p, piece in enumerate(pieces):
        if piece["kind"] == "cell":
            if not piece["complete"]:
                break
            ordinal += 1
            units.append(
                {
                    "kind": "cell",
                    "text": piece["text"],
                    "engine": piece["engine"],
                    "label": piece["label"],
                    "ordinal": ordinal,
                    "piece": p,
                }
            )
        else:
            units.extend(
                {"kind": "inline", "text": match.group(1), "piece": p}
                for match in inline_matches(piece["text"])
            )
    return units


def _attach_units(
    pieces: list[dict[str, Any]], units: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Each piece with the indexes of the units whose results it shows."""
    attached = [{**piece, "units": []} for piece in pieces]
    for i, unit in enumerate(units):
        piece = attached[unit["piece"]]
        if piece["kind"] == "cell":
            piece["unit"] = i
        else:
            piece["units"].append(i)
    return attached


def _substitute_inline(text: str, values: Sequence[str]) -> str:
    """``text`` with its first ``len(values)`` inline expressions replaced."""
    out = []
    end = 0
    for match, value in zip(inline_matches(text), values):
        out += [text[end : match.start()], value]
        end = match.end()
    return "".join(out) + text[end:]


def cell_code(text: str) -> str:
    """The code inside a cell, without its fences."""
    lines = text.split("\n")[1:]
    if lines and re.match(r"^`{3,}[ \t]*$", lines[-1]):
        lines = lines[:-1]
    return "\n".join(lines)


# --- HTML ---------------------------------------------------------------------

_MARKDOWN = (
    MarkdownIt("commonmark", {"html": True})
    .enable(["table", "strikethrough"])
    .use(footnote_plugin)
)


def markdown_fragment_html(markdown: str) -> str:
    """``markdown`` as HTML, safe to show in a document."""
    return _safe_html(_MARKDOWN.render(markdown))


def _safe_html(text: str) -> str:
    """``text`` with the raw tags a document must not use escaped or removed."""
    # Stripping first, so removing a tag cannot join the pieces around it
    # into a tag the filter would have escaped.
    return filter_raw_tags(strip_navigation_tags(text))


# The raw HTML tags GitHub Flavored Markdown escapes, as R's commonmark does:
# they run code, restyle the page, or swallow everything after them.
_FILTERED_TAGS = re.compile(
    r"<(/?(?:title|textarea|style|xmp|iframe|noembed|noframes|script|plaintext)"
    r"(?=[\s/>]|\Z))",
    re.IGNORECASE,
)


def filter_raw_tags(text: str) -> str:
    """``text`` with the opening ``<`` of each filtered tag escaped."""
    return _FILTERED_TAGS.sub(r"&lt;\1", text)


# A tag with no closing `>` still counts: the next piece's markup closes it.
_NAVIGATION_TAGS = re.compile(r"</?(meta|base|form)\b[^>]*(?:>|\Z)", re.IGNORECASE)


def strip_navigation_tags(text: str) -> str:
    """Remove ``<meta>``, ``<base>``, and ``<form>`` tags.

    A meta refresh, a base, or a form can send a reader's browser, and the
    document's data, elsewhere, and a saved report.html has no drawer to
    strip them. Removing only the tags leaves a form's contents in place.
    Removal repeats until nothing matches, so a tag split by another tag
    cannot rejoin into a working one.
    """
    while True:
        stripped = _NAVIGATION_TAGS.sub("", text)
        if stripped == text:
            return text
        text = stripped


def convert_divs(text: str) -> str:
    """``:::`` lines as HTML blocks, since the Markdown parser has no fenced divs.

    Markdown between HTML blocks separated by blank lines is still parsed.
    """
    lines = text.split("\n")
    out = []
    for line, fenced in zip(lines, fenced_lines(lines)):
        if not fenced and _DIV_OPEN.match(line):
            out.append(_div_open_html(line))
        elif not fenced and _DIV_CLOSE.match(line):
            out.append("\n</div>\n")
        else:
            out.append(line)
    return "\n".join(out)


def _div_open_html(line: str) -> str:
    attrs = re.sub(r"^:{3,}[ \t]*", "", line)
    attrs = re.sub(r"^\{(.*)\}[ \t]*$", r"\1", attrs)
    classes = [c[1:] for c in re.findall(r"\.[A-Za-z][A-Za-z0-9_-]*", attrs)]
    if not re.match(r"^[{.]", attrs) and "=" not in attrs:
        classes.append(attrs.strip())
    title = re.search(r'title="([^"]*)"', attrs)
    if any(c.startswith("callout") for c in classes):
        classes = ["callout", *classes]
    out = f'\n<div class="{html.escape(" ".join(classes))}">\n'
    if title:
        out += f'<p class="callout-title">{html.escape(title.group(1))}</p>\n'
    return out + "\n"


_LEADING_FOLD = re.compile(
    r"(?s)^\s*" + re.escape(CODE_FOLD) + r"((?:(?!</details>).)*)</details>\s*"
)
_TRAILING_FOLD = re.compile(
    r"(?s)" + re.escape(CODE_FOLD) + r"(?:(?!</details>).)*</details>\s*$"
)


def merge_code_folds(pieces: Sequence[str]) -> list[str]:
    """Join the code folds of cells with nothing between them.

    A piece's leading fold moves into the fold that ends the piece before
    it. The emptied piece stays in place, since the view patches pieces by
    index. Code inside a fold is escaped, so ``</details>`` only ever closes
    one.
    """
    out = list(pieces)
    previous: int | None = None
    for i, piece in enumerate(out):
        leading = _LEADING_FOLD.match(piece)
        if previous is not None and leading:
            out[i] = piece[leading.end() :]
            out[previous] = (
                re.sub(r"</details>\s*$", "", out[previous])
                + leading.group(1)
                + "</details>\n"
            )
        if not out[i].strip():
            continue
        previous = i if _TRAILING_FOLD.search(out[i]) else None
    return out


def artifact_header_html(frontmatter: dict[str, Any]) -> list[str]:
    """The document's title block, or nothing when it has no title."""
    title = frontmatter.get("title")
    if title is None:
        return []
    subtitle = frontmatter.get("subtitle")
    sub = (
        f'<p class="subtitle">{html.escape(str(subtitle))}</p>'
        if subtitle is not None
        else ""
    )
    return [f"<header><h1>{html.escape(str(title))}</h1>{sub}</header>"]


def artifact_pending_html(text: str) -> str:
    return f'<div class="commons-pending">{text}</div>'


def artifact_error_html(message: str) -> str:
    return f'<div class="commons-cell-error">{html.escape(message)}</div>'


def artifact_error_inline(message: str) -> str:
    return (
        f'<span class="commons-inline-error" title="{html.escape(message, quote=True)}">'
        "error</span>"
    )


def artifact_document_html(title: str, pieces: Sequence[str]) -> str:
    """A standalone page for the pieces, under the same policy as the drawer's frame."""
    css = (
        resources.files("commons")
        .joinpath("www", "commons-chat", "commons-document.css")
        .read_text(encoding="utf-8")
    )
    return (
        '<!doctype html>\n<html><head><meta charset="utf-8">'
        '<meta http-equiv="Content-Security-Policy" content="default-src '
        "'none'; style-src 'unsafe-inline'; img-src data:; form-action 'none'; "
        "base-uri 'none'\"><title>"
        + html.escape(title)
        + "</title><style>\n"
        + css
        + "\n</style></head><body><main>\n"
        + _safe_html("\n".join(pieces))
        + "\n</main></body></html>\n"
    )


def _fence_for(text: str) -> str:
    """A backtick fence longer than any run of backticks in ``text``."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def _code_block(text: str, info: str = "") -> str:
    fence = _fence_for(text)
    return f"{fence}{info}\n{text}\n{fence}\n\n"


def _is_table(value: Any) -> bool:
    """Whether ``value`` is a frame, without reading its rows."""
    return not isinstance(value, dict) and any(
        hasattr(value, name) for name in ("to_pylist", "to_dicts", "to_dict")
    )


def _table_cells(value: Any) -> tuple[list[Any], list[list[Any]]] | None:
    """A frame's column names and its rows, each a list in column order.

    Positions rather than names place each value, so columns that share a
    name each keep their own.
    """
    if _is_instance(value, "pandas", "DataFrame"):
        rows = value.itertuples(index=False, name=None)
        return list(value.columns), [[_scalar(cell) for cell in row] for row in rows]
    if hasattr(value, "column_names") and hasattr(value, "columns"):  # Arrow
        columns = [column.to_pylist() for column in value.columns]
        return list(value.column_names), [list(row) for row in zip(*columns)]
    if hasattr(value, "rows") and hasattr(value, "columns"):  # polars
        return list(value.columns), [list(row) for row in value.rows()]
    if not hasattr(value, "to_dict"):
        return None
    try:
        records = value.to_dict(orient="records")
    except TypeError:
        return None
    if not isinstance(records, list):
        return None
    names = list(dict.fromkeys(key for record in records for key in record))
    return names, [[record.get(name) for name in names] for record in records]


def _scalar(value: Any) -> Any:
    """A pandas cell as Python's own value: ``None`` for any missing one."""
    pandas = sys.modules.get("pandas")
    if pandas is not None and pandas.api.types.is_scalar(value) and pandas.isna(value):
        return None  # NA, NaN, NaT, and None alike
    numpy = sys.modules.get("numpy")
    if numpy is not None and isinstance(value, numpy.generic):
        return value.item()
    return value


def _value_markdown(value: Any) -> str:
    """The Markdown that shows a cell's value, or ``""`` when there is none."""
    if value is None:
        return ""
    if isinstance(value, OpaqueValue):
        return _code_block(value.text)
    if _is_table(value):
        cells = _table_cells(_shown_frame(_head(value, TABLE_ROWS)))
        if cells is not None:
            names, rows = cells
            if not names:
                return f"\nA table of {_row_count(value)} rows and no columns.\n\n"
            table = _table_markdown(names, rows)
            hidden = _row_count(value) - len(rows)
            if hidden > 0:
                table += f"\n\n{hidden} more rows not shown"
            return "\n" + table + "\n\n"
    return _code_block(repr(value))


# A backslash before any ASCII punctuation mark makes it literal in Markdown.
_PUNCTUATION = re.compile(r"([!-/:-@\[-`{-~])")
_LINE_BREAK = re.compile(r"\r\n|[\r\n]")


def _literal(text: str) -> str:
    """``text`` as written, neither markup nor Markdown, on one line."""
    return _PUNCTUATION.sub(r"\\\1", _LINE_BREAK.sub(" ", text))


def _table_markdown(names: list[Any], rows: list[list[Any]]) -> str:
    if not rows:
        return "No rows."
    lines = [
        "| " + " | ".join(_literal(str(name)) for name in names) + " |",
        "|" + "|".join("---" for _ in names) + "|",
    ]
    lines.extend(
        "| " + " | ".join(_literal(render_value(cell)) for cell in row) + " |"
        for row in rows
    )
    return "\n".join(lines)


def _shown_frame(value: Any) -> Any:
    """A pandas frame with one header row, and its index as columns when it labels rows."""
    if not _is_instance(value, "pandas", "DataFrame"):
        return value
    import pandas

    if isinstance(value.columns, pandas.MultiIndex):
        value = value.copy()
        value.columns = [
            " ".join(str(part) for part in name if str(part)) for name in value.columns
        ]
    index = value.index
    default = (
        isinstance(index, pandas.RangeIndex)
        and index.start == 0
        and index.step == 1
        and index.name is None
    )
    if default:
        return value
    return value.reset_index(allow_duplicates=True)


def _head(value: Any, n: int) -> Any:
    """The first ``n`` rows of a frame, without reading the rest."""
    if hasattr(value, "slice") and hasattr(value, "num_rows"):
        return value.slice(0, n)
    if hasattr(value, "head"):
        return value.head(n)
    return value


def _row_count(value: Any) -> int:
    try:
        return len(value)
    except TypeError:
        return 0


def _plot_markdown(plot: Plot) -> str:
    data = base64.b64encode(plot.display_png).decode("ascii")
    return f"![](data:image/png;base64,{data})\n\n"


def _cell_markdown(code: str, reply: Result | Error) -> str:
    """A cell's code fold, printed output, value, figures, and any error.

    The HTML here ends with a blank line, so Markdown that follows directly,
    such as a figure, is not read as part of the HTML block.
    """
    fence = _fence_for(code)
    parts = [
        f"\n{CODE_FOLD}\n\n{fence}python\n{code}\n{fence}\n\n</details>\n\n",
    ]
    printed = "".join(
        s.text for s in reply.output if isinstance(s, Text) and s.stream == "stdout"
    )
    if printed.strip():
        parts.append(_code_block(printed.rstrip("\n")))
    if isinstance(reply, Result):
        parts.append(_value_markdown(reply.value))
    parts.extend(_plot_markdown(s) for s in reply.output if isinstance(s, Plot))
    if isinstance(reply, Error):
        parts.append(
            f'\n<div class="commons-cell-error">{html.escape(reply.message)}</div>\n\n'
        )
    return "".join(parts)


def _inline_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, OpaqueValue):
        return value.text
    return str(value)


# --- resolving a document's `commons` calls -----------------------------------


def resolve_artifact_input(commons: Any, method: Any, arguments: Any) -> Any:
    """Answer a document's call to a ``commons`` method on the real object.

    The method and its arguments come from the document's code, so both are
    checked before anything runs. The answer is a table or a plain value;
    anything else could not cross into the document's session intact.
    """
    if not isinstance(method, str) or method not in ARTIFACT_COMMONS_METHODS:
        names = ", ".join(f"`commons.{m}()`" for m in ARTIFACT_COMMONS_METHODS)
        raise ValueError(f"Documents can call {names} only.")
    if not isinstance(arguments, dict) or not _is_plain_value(arguments):
        raise ValueError("Arguments must be strings, numbers, or lists of them.")
    # Runs on a worker thread, and the data sources' connections are not safe
    # to share across threads, so documents' calls on one commons take turns.
    with _resolve_lock(commons):
        abandoned = ABANDONED.get()
        if abandoned is not None and abandoned.is_set():
            raise ValueError("The document stopped waiting for this answer.")
        value = getattr(commons, method)(**arguments)
    if method == "measure":
        value = _measure_data(value)
    value = _pandas_as_arrow(value)
    if not _is_table(value):
        value = _plain(value)
        if not _is_plain_value(value):
            raise ValueError(
                "It returned neither a table nor a value, which documents can't use."
            )
    payload = encode_value(value)
    if payload.get("encoding") == "repr" or _reply_length(payload) > STREAM_LIMIT:
        # Only its text would reach the document, which would then show
        # that text as if it were the answer.
        raise ValueError(
            "The answer can't be sent to the document whole: it is too large, "
            "or it holds values a table can't keep."
        )
    return value


# One lock per commons, by identity, so a commons need not be hashable. A
# lock goes when its commons does.
_RESOLVE_LOCKS: dict[int, threading.Lock] = {}
_RESOLVE_LOCKS_LOCK = threading.Lock()

# Set once the document stopped waiting for this request's answer, so a
# call still queued behind another never starts.
ABANDONED: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    "ABANDONED", default=None
)


def _resolve_lock(commons: Any) -> threading.Lock:
    key = id(commons)
    with _RESOLVE_LOCKS_LOCK:
        lock = _RESOLVE_LOCKS.get(key)
        if lock is None:
            lock = _RESOLVE_LOCKS[key] = threading.Lock()
            try:
                weakref.finalize(commons, _RESOLVE_LOCKS.pop, key, None)
            except TypeError:
                pass  # It cannot be weakly referenced, so its lock stays.
        return lock


def _pandas_as_arrow(value: Any) -> Any:
    """A pandas frame or series as an Arrow table, which the document turns back.

    A pandas frame crosses as pandas, whose integer columns with nulls
    become floats on the way and round large values. An Arrow table keeps
    them, and the document's ``commons`` makes pandas of it exactly. A
    series becomes a one-column frame, as it would crossing as pandas.
    """
    if _is_instance(value, "pandas", "Series"):
        value = value.to_frame()
    if not _is_instance(value, "pandas", "DataFrame"):
        return value
    try:
        import pyarrow

        return pyarrow.Table.from_pandas(_deduplicated_columns(value))
    except Exception:  # noqa: BLE001 - the frame is then sent as it is
        return value


def _measure_data(value: Any) -> Any:
    """The data behind a measure's styled table or plot, as call_measure keeps it."""
    if _is_instance(value, "great_tables", "GT"):
        return getattr(value, "_tbl_data", value)
    if _is_instance(value, "plotnine", "ggplot") and _is_table(value.data):
        return value.data
    return value


def _reply_length(payload: dict[str, Any]) -> int:
    """The length of the line that answers a request with ``payload``."""
    # The id is the longest a request's can be; the encoding matches the
    # channel's, where `ensure_ascii` escapes any other character.
    body = {"type": "reply", "id": "0" * 64, "value": payload, "error": ""}
    return len(json.dumps(body, ensure_ascii=True)) + 1


def _is_plain_value(value: Any) -> bool:
    """A string, Python number, or ``None``, or a list or dict of them."""
    if value is None or isinstance(value, (str, bool, int, float)):
        return True
    if isinstance(value, list):
        return all(_is_plain_value(item) for item in value)
    if isinstance(value, dict):
        return all(isinstance(k, str) and _is_plain_value(v) for k, v in value.items())
    return False


# Most digits an integer may have and still be written as JSON.
_INT_DIGITS = sys.get_int_max_str_digits() or 4300


def _plain(value: Any) -> Any:
    """``value`` with every number made Python's when that keeps it exact.

    A number that would change, such as a third as a float, is left as it
    is, and `_is_plain_value` then refuses it.
    """
    if isinstance(value, list):
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (str, bool, int, float)):
        return value
    numpy = sys.modules.get("numpy")
    if numpy is not None and isinstance(value, (numpy.number, numpy.bool_)):
        # NumPy's numbers, such as a pandas column's sum or a comparison.
        # Arrays, even of one element, and dates keep their type and are
        # refused.
        item = value.item()
        if isinstance(item, (bool, int, float)):
            return item
        value = item
    if isinstance(value, numbers.Integral):
        return int(value)
    if isinstance(value, numbers.Rational) and value.denominator == 1:
        return int(value.numerator)
    if isinstance(value, numbers.Number):
        # Decimal among them; `Number` itself promises no float().
        exact: Any = value
        try:
            number = float(exact)
            if number == value:
                return number
            # A whole number too large for a float to hold exactly, unless it
            # has more digits than the channel could take.
            if abs(getattr(exact, "adjusted", lambda: 0)()) > _INT_DIGITS:
                return value
            whole = int(exact)
            if whole == value:
                return whole
        except (ArithmeticError, TypeError, ValueError):
            return value
    return value


# --- the run ------------------------------------------------------------------


@dataclass(frozen=True)
class KnitOutcome:
    """How a run went: each piece's HTML, and the errors to report to the model."""

    html: list[str]
    errors: list[str] = field(default_factory=list)


Notify = Callable[[dict[str, Any]], None]
Resolve = Callable[[str, Any], Any]


class ArtifactRun:
    """Knits one version of a document in its own sandboxed session.

    Outputs are kept per code unit, a cell or an inline expression in
    document order. When a unit's text changes, it runs again, and so does
    every unit after it, since they may read what it defined.
    ``notify`` receives the view's updates: ``pieces`` with the HTML of the
    pieces that changed, and ``status`` while the run waits on its code. It
    is called with the run's lock held, from the caller's thread or the
    session's, so it must hand the update on without blocking.
    ``shown`` says whether this run is the one the view shows; a run
    superseded by a newer version keeps going, so its edit can report how
    it went, but stops updating the view. ``resolve`` answers the document's
    ``commons`` calls on the host, from a worker thread.
    """

    def __init__(
        self,
        artifact_id: str,
        title: str,
        *,
        resolve: Resolve,
        notify: Notify,
        shown: Callable[[], bool] = lambda: True,
        network: Network = "none",
        worker: Callable[..., Worker] = Worker,
    ) -> None:
        self.artifact_id = artifact_id
        self.title = title
        self._resolve = resolve
        self._notify = notify
        self._shown = shown
        self._network: Network = network
        self._make_worker = worker
        self._lock = threading.RLock()
        self._thread: WorkerThread | None = None
        # The sessions that have the document's `commons`. A session that
        # restarts mid-run is a new worker, so it is defined again.
        self._initialized: weakref.WeakSet[Worker] = weakref.WeakSet()
        # Units waiting to run, in order, each with the unit it was queued
        # as; one whose unit has since changed is skipped.
        self._pending: collections.deque[tuple[int, dict[str, Any]]] = (
            collections.deque()
        )
        self._running = False
        self._pumping = False
        self._idle: list[Callable[[], None]] = []
        self._unclosed: str | None = None
        self._front: dict[str, Any] | None = None
        self._front_error: str | None = None
        self._units: list[dict[str, Any]] = []
        self._pieces: list[dict[str, Any]] = []
        self._sent: list[str] = []
        self._cache: dict[str, str] = {}
        self.cancelled = False

    # ---- driving the run ---------------------------------------------------

    def update(self, source: str, complete: bool = False) -> None:
        """Bring the run up to date with the source received so far.

        Validates the frontmatter once it closes, queues every newly complete
        code unit, and sends the pieces whose HTML changed.
        """
        with self._lock:
            if self.cancelled:
                return
            if self._front is None and self._front_error is None:
                split = split_artifact_source(source, complete=complete)
                if split is None:
                    if complete:
                        self._front_error = (
                            "The frontmatter that opens the document needs a "
                            "closing `---` line."
                        )
                        self._status("failed", self._front_error)
                    return
                try:
                    self._front = validate_artifact_frontmatter(split[0])
                except ArtifactInvalid as exc:
                    self._front_error = str(exc)
                    self._status("failed", self._front_error)
                    return
            if self._front_error is not None:
                return
            split = split_artifact_source(source, complete=complete)
            body = split[1] if split is not None else ""
            pieces = segment_artifact_body(body, complete=complete)
            units = artifact_units(pieces)
            changed = False
            for i, unit in enumerate(units):
                if i >= len(self._units):
                    self._units.append({**unit, "status": "pending"})
                elif changed or self._units[i]["text"] != unit["text"]:
                    changed = True
                    self._units[i] = {**unit, "status": "pending"}
                else:
                    continue
                self._pending.append((i, self._units[i]))
            if complete:
                ordinal = unclosed_cell(pieces)
                self._unclosed = (
                    None
                    if ordinal is None
                    else f"Cell {ordinal} has no closing fence, so it did not run."
                )
            self._pieces = _attach_units(pieces, units)
            self._emit()
        self._pump()

    def finish(self, source: str) -> concurrent.futures.Future[KnitOutcome]:
        """Settle once every queued unit has run, with the run's outcome."""
        outcome: concurrent.futures.Future[KnitOutcome] = concurrent.futures.Future()
        self.update(source, complete=True)
        with self._lock:
            if self._front_error is not None:
                self.close()
                outcome.set_result(KnitOutcome(html=[], errors=[self._front_error]))
                return outcome
            if any(u["status"] == "pending" for u in self._units):
                self._status("running")

            def settle() -> None:
                self.close()
                with self._lock:
                    self._emit()
                    outcome.set_result(
                        KnitOutcome(html=list(self._sent), errors=self._errors())
                    )

            idle = not self._running and not self._pending
            if not idle:
                self._idle.append(settle)
        if idle:
            settle()
        return outcome

    def cancel(self) -> None:
        with self._lock:
            self.cancelled = True
        self.close()

    def close(self) -> None:
        """Close the document's session. A later unit starts a fresh one."""
        with self._lock:
            thread, self._thread = self._thread, None
        if thread is not None:
            thread.close()

    # ---- running units -----------------------------------------------------

    def _pump(self) -> None:
        """Start the next waiting unit unless one is running, one at a time.

        A unit that finishes calls this again, so the units run in order.
        Only one thread starts units at a time; a unit that finishes while
        another thread is starting units leaves the next start to it.
        """
        with self._lock:
            if self._pumping:
                return
            self._pumping = True
        while True:
            idle: list[Callable[[], None]] = []
            with self._lock:
                started = self._start_next()
                if started is None:
                    self._pumping = False
                    if not self._running and not self._pending:
                        idle, self._idle = self._idle, []
            if started is None:
                for settle in idle:
                    settle()
                return
            future, i, unit = started
            future.add_done_callback(
                lambda done, i=i, unit=unit: self._finished(i, unit, done)
            )

    def _start_next(
        self,
    ) -> tuple[concurrent.futures.Future[dict[str, Any]], int, dict[str, Any]] | None:
        """Schedule the next unit still current, or ``None``. Needs the lock."""
        while not self._running and self._pending:
            i, unit = self._pending.popleft()
            if self.cancelled or self._units[i] is not unit:
                continue
            future = self._ensure_thread().schedule(
                lambda worker, unit=unit: self._run_unit(worker, unit)
            )
            if future is None:
                self._apply(i, unit, _unit_failure("the document's session is closed."))
                continue
            self._running = True
            return future, i, unit
        return None

    def _finished(
        self,
        i: int,
        unit: dict[str, Any],
        done: concurrent.futures.Future[dict[str, Any]],
    ) -> None:
        result = self._settle(done)
        with self._lock:
            if result is not None:
                self._apply(i, unit, result)
            self._running = False
        self._pump()

    def _apply(self, i: int, unit: dict[str, Any], result: dict[str, Any]) -> None:
        """Record unit ``i``'s result, unless it changed while it ran. Needs the lock."""
        if self._units[i] is unit:
            self._units[i] = {**unit, **result}
            self._emit()

    def _settle(
        self, done: concurrent.futures.Future[dict[str, Any]]
    ) -> dict[str, Any] | None:
        """A finished unit's result, closing the session when it was lost."""
        if done.cancelled():
            return None if self.cancelled else _unit_failure("the run was stopped.")
        exc = done.exception()
        if exc is not None:
            self.close()
            return _unit_failure(str(exc) or type(exc).__name__)
        result = done.result()
        if result.pop("lost", False):
            # Later units start a fresh session.
            self.close()
        return result

    def _ensure_thread(self) -> WorkerThread:
        if self._thread is None:

            async def on_request(method: str, arguments: Any) -> Any:
                return await ask_host(self._resolve, method, arguments)

            self._thread = WorkerThread(
                self._make_worker(network=self._network, on_request=on_request)
            )
        return self._thread

    async def _run_unit(self, worker: Worker, unit: dict[str, Any]) -> dict[str, Any]:
        if unit["kind"] == "cell" and unit["engine"] != ENGINE:
            message = f"Only Python cells run, not `{unit['engine']}`."
            return {
                "status": "error",
                "error": message,
                "html": artifact_error_html(message),
            }
        if worker not in self._initialized:
            init = await worker.run(KNIT_INIT)
            if not isinstance(init, Result):
                return {**_unit_failure(_failure_text(init)), "lost": True}
            self._initialized.add(worker)
        # Python reads leading spaces as an indent, which `{python}  x` has.
        code = (
            cell_code(unit["text"]) if unit["kind"] == "cell" else unit["text"].strip()
        )
        reply = await worker.run(code)
        if isinstance(reply, Failure):
            return {**_unit_failure(reply.message), "lost": not reply.kept_session}
        error = reply.message if isinstance(reply, Error) else None
        status = "done" if error is None else "error"
        if unit["kind"] == "inline":
            value = (
                html.escape(_inline_text(reply.value))
                if isinstance(reply, Result)
                else artifact_error_inline(reply.message)
            )
            return {"status": status, "error": error, "value": value}
        html_text = markdown_fragment_html(_cell_markdown(code, reply))
        return {"status": status, "error": error, "html": html_text}

    # ---- the view ----------------------------------------------------------

    def _errors(self) -> list[str]:
        errors = []
        for unit in self._units:
            if unit["status"] != "error":
                continue
            if unit["kind"] == "cell":
                where = f"Cell {unit['ordinal']}"
                if unit.get("label"):
                    where += f" (`{unit['label']}`)"
            else:
                where = f"Inline `{{python}} {unit['text']}`"
            errors.append(f"{where}: {unit['error']}")
        if self._unclosed is not None:
            errors.append(self._unclosed)
        return errors

    def _status(self, status: str, error: str | None = None) -> None:
        if self.cancelled or not self._shown():
            return
        self._notify(
            {"type": "status", "id": self.artifact_id, "status": status, "error": error}
        )

    def _emit(self) -> None:
        """Send only the pieces whose HTML changed since the last call."""
        if self.cancelled:
            return
        front = dict(self._front or {})
        front.setdefault("title", self.title)
        # The cache keeps only what this render used, so a block that grew
        # chunk by chunk leaves no trail of its earlier renderings.
        used: dict[str, str] = {}
        rendered = artifact_header_html(front) + merge_code_folds(
            [self._piece_html(piece, used) for piece in self._pieces]
        )
        self._cache = used
        old = self._sent
        changed = [
            i for i, text in enumerate(rendered) if i >= len(old) or old[i] != text
        ]
        shrunk = len(rendered) < len(old)
        self._sent = rendered
        if (changed or shrunk) and self._shown():
            self._notify(
                {
                    "type": "pieces",
                    "id": self.artifact_id,
                    "pieces": [{"index": i, "html": rendered[i]} for i in changed],
                    "count": len(rendered),
                }
            )

    def _piece_html(self, piece: dict[str, Any], used: dict[str, str]) -> str:
        if piece["kind"] == "cell":
            index = piece.get("unit")
            if index is None:
                if self._unclosed is not None:
                    return artifact_error_html(self._unclosed)
                return artifact_pending_html("Writing code…")
            unit = self._units[index]
            if unit["status"] == "pending":
                return artifact_pending_html("Running…")
            return unit["html"]
        values = []
        for i in piece["units"]:
            unit = self._units[i] if i < len(self._units) else None
            values.append(
                PENDING_INLINE
                if unit is None or unit["status"] == "pending"
                else unit["value"]
            )
        text = _substitute_inline(piece["text"], values)
        cached = used.get(text) or self._cache.get(text)
        if cached is None:
            cached = markdown_fragment_html(convert_divs(text))
        used[text] = cached
        return cached


async def ask_host(resolve: Resolve, method: str, arguments: Any) -> Any:
    """Answer a document's request with ``resolve``, on a worker thread.

    The thread sees this context, so ``resolve`` can tell that the request
    was given up, by a cancel or the host's time limit, while it waited
    its turn.
    """
    abandoned = threading.Event()
    ABANDONED.set(abandoned)
    try:
        return await asyncio.to_thread(resolve, method, arguments)
    except asyncio.CancelledError:
        abandoned.set()
        raise
    except Exception as exc:
        raise RuntimeError(
            f"`commons.{method}()` failed: {exc or type(exc).__name__}"
        ) from exc


def unclosed_cell(pieces: Sequence[dict[str, Any]]) -> int | None:
    """The ordinal of the cell a finished document never closed, if any."""
    cells = [piece for piece in pieces if piece["kind"] == "cell"]
    for ordinal, piece in enumerate(cells, start=1):
        if not piece["complete"]:
            return ordinal
    return None


def _unit_failure(message: str) -> dict[str, Any]:
    return {
        "status": "error",
        "error": message,
        "html": artifact_error_html(message),
        "value": artifact_error_inline(message),
    }


def _failure_text(reply: Result | Error | Failure) -> str:
    if isinstance(reply, Error):
        return reply.message
    if isinstance(reply, Failure):
        return reply.message
    return "the document's session could not start."
