"""Turns a document's prose and results into HTML that is safe to show.

A model writes the prose and the code, so this removes or escapes the tags that
run scripts, restyle the page, or redirect the reader. The page's content
security policy blocks scripts in attributes, such as `onclick`. Table cells
show their text as written.

pkg-r/R/artifact-knit.R does the same for R documents, and
tests/shared/artifact-render.json pins what both must agree on.
"""

from __future__ import annotations

import base64
import html
import re
import sys
from collections.abc import Sequence
from importlib import resources
from typing import Any

from markdown_it import MarkdownIt
from mdit_py_plugins.footnote import footnote_plugin

from .._execution._protocol import Error, OpaqueValue, Plot, Result, Text
from .._measure_results import _is_instance
from .._rows import render_value
from ._segment import _DIV_CLOSE, _DIV_OPEN, fenced_lines

__all__ = [
    "artifact_document_html",
    "markdown_fragment_html",
    "merge_code_folds",
]

# Matches the fold that `_cell_markdown` writes, so `merge_code_folds` can
# join adjacent ones.
CODE_FOLD = '<details class="commons-code"><summary>Code</summary>'

# The most rows a table in a document shows.
TABLE_ROWS = 50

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


def artifact_document_html(
    title: str, pieces: Sequence[str], styles: str = ""
) -> str:
    """A standalone page for the pieces, under the same policy as the drawer's frame.

    ``styles`` is ``<style>`` elements for the page's head, written as they are.
    """
    css = (
        resources.files("commons")
        .joinpath("www", "commons-chat", "commons-document.css")
        .read_text(encoding="utf-8")
    )
    return (
        '<!doctype html>\n<html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta http-equiv="Content-Security-Policy" content="default-src '
        "'none'; style-src 'unsafe-inline'; img-src data:; form-action 'none'; "
        "base-uri 'none'\"><title>"
        + html.escape(title)
        + "</title><style>\n"
        + css
        + "\n</style>"
        + styles
        + "</head><body><main>\n"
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
