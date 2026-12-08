"""Finding a shared plot or table in the turns, with the code that made it.

The code is assembled from the conversation's tool calls and written with
the public ``commons`` methods, so it runs against the app's own object.
"""

from __future__ import annotations

import ast
import html
import importlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from chatlas.types import ContentText, ContentToolRequest, ContentToolResult

__all__ = ["SharedOutput", "plot_code_title", "share_output_find"]

# Calls whose first argument, or `label`, is a plot's title.
_TITLE_CALLS = {"set_title", "title", "suptitle", "ggtitle"}

_HANDLE = re.compile(r"Available to `run_python` as `(r[0-9]+)`")


@dataclass(frozen=True)
class SharedOutput:
    """A plot or table found in the turns, and where it came from."""

    kind: str
    title: str | None
    html: str
    code: str | None
    question: str | None


@dataclass
class _ToolCall:
    request: ContentToolRequest
    question: str | None
    result: ContentToolResult | None = None


def share_output_find(turns: Sequence[Any], id: str) -> SharedOutput | None:
    """The output ``id`` names, or None when it is not in the turns."""
    if not re.fullmatch(r"[0-9a-f]+", id):
        return None
    calls = _tool_calls(turns)
    open_mark = f"<!--commons-share:{id}-->"
    close_mark = f"<!--/commons-share:{id}-->"
    for index, call in enumerate(calls):
        markup = _result_html(call.result)
        start = markup.find(open_mark)
        if start < 0:
            continue
        end = markup.find(close_mark, start)
        attrs = re.search(
            rf'data-commons-share="{id}" data-commons-share-kind="(\w+)"'
            r'(?: data-commons-share-title="([^"]*)")?',
            markup,
        )
        if attrs is None or end < 0:
            return None
        title = html.unescape(attrs.group(2)) if attrs.group(2) else None
        return SharedOutput(
            kind=attrs.group(1),
            title=title,
            html=markup[start + len(open_mark) : end],
            code=_share_code(calls, index),
            question=call.question,
        )
    return None


def _result_html(result: ContentToolResult | None) -> str:
    if result is None or not isinstance(result.extra, dict):
        return ""
    display = result.extra.get("display")
    if not isinstance(display, dict):
        return ""
    markup = display.get("html") or display.get("markdown")
    return "" if markup is None else str(markup)


def _tool_calls(turns: Sequence[Any]) -> list[_ToolCall]:
    """Each tool request with its result and the question it answered."""
    calls: list[_ToolCall] = []
    results: dict[str, ContentToolResult] = {}
    question: str | None = None
    for turn in turns:
        for content in turn.contents:
            if isinstance(content, ContentToolRequest):
                calls.append(_ToolCall(content, question))
            elif isinstance(content, ContentToolResult) and content.request:
                results[content.request.id] = content
        if turn.role == "user":
            text = " ".join(
                c.text for c in turn.contents if type(c) is ContentText
            ).split()
            if text:
                question = " ".join(text)
    for call in calls:
        call.result = results.get(call.request.id)
    return calls


def _arguments(request: ContentToolRequest) -> dict[str, Any]:
    arguments = request.arguments
    return arguments if isinstance(arguments, dict) else {}


def _share_code(calls: list[_ToolCall], index: int) -> str | None:
    request = calls[index].request
    arguments = _arguments(request)
    if request.name == "run_python":
        return _run_python_slice(calls, index)
    if request.name == "run_sql":
        return _sql_call_code(arguments)
    if request.name.startswith("call_"):
        return _trusted_call_code(request.name, arguments)
    return None


def _trusted_call_code(tool: str, arguments: dict[str, Any]) -> str:
    """The ``commons`` method call that does what the tool call did."""
    args = dict(arguments)
    parameters = args.pop("arguments", None)
    if isinstance(parameters, str):
        try:
            parameters = json.loads(parameters) if parameters.strip() else {}
        except ValueError:
            parameters = None
    if parameters:
        args["arguments"] = parameters
    where = args.get("where")
    if isinstance(where, list):
        # Conditions read best as the triples `metrics()` also accepts.
        args["where"] = [
            [c.get("column"), c.get("op"), c.get("value")] if isinstance(c, dict) else c
            for c in where
        ]
    method = tool.removeprefix("call_")
    return _call("commons." + method, {k: v for k, v in args.items() if v is not None})


def _sql_call_code(arguments: dict[str, Any]) -> str:
    args: dict[str, Any] = {"query": _SQL(str(arguments.get("sql", "")))}
    if arguments.get("source") is not None:
        args["source"] = arguments["source"]
    return _call("commons.run_sql", args)


class _SQL(str):
    """A query, written as it was typed when it spans lines."""

    def __repr__(self) -> str:
        raw = '"""' not in self and not self.endswith(('"', "\\"))
        if "\n" in self and raw:
            return f'r"""{self}"""'
        return str.__repr__(self)


def _call(function: str, args: dict[str, Any]) -> str:
    """``function(name=value, ...)``, one argument per line when it is long."""
    parts = [f"{name}={value!r}" for name, value in args.items()]
    line = f"{function}({', '.join(parts)})"
    # A multi-line query keeps its own lines.
    if all(len(part) <= 80 for part in line.splitlines()):
        return line
    return f"{function}(\n" + "".join(f"    {part},\n" for part in parts) + ")"


@dataclass
class _Chunk:
    defs: set[str]
    uses: set[str]
    imports: list[str]
    body: str
    # Names a method call may change in place, such as `df.dropna(inplace=True)`.
    changes: set[str] = field(default_factory=set)
    # Names the imports bind, which are modules rather than data.
    modules: set[str] = field(default_factory=set)


def _run_python_slice(calls: list[_ToolCall], index: int) -> str | None:
    """The code behind a plot, with only the earlier code it depends on.

    Walking back from the plot's code, an earlier call is kept when it defines
    something a kept call uses. Results available as ``r1``, ``r2``, and so
    on become the calls that produced them.
    """
    chunks: dict[int, _Chunk] = {}
    for i, call in enumerate(calls[: index + 1]):
        if call.request.name != "run_python":
            continue
        if i < index and not _succeeded(call.result):
            continue
        code = _arguments(call.request).get("code")
        chunk = _chunk(code) if isinstance(code, str) else None
        if chunk is not None:
            chunks[i] = chunk
    target = chunks.get(index)
    if target is None:
        code = _arguments(calls[index].request).get("code")
        return code if isinstance(code, str) else None

    modules = {name for chunk in chunks.values() for name in chunk.modules}
    needed = set(target.uses)
    kept = [target]
    for i in sorted(chunks, reverse=True):
        if i == index:
            continue
        chunk = chunks[i]
        changes = chunk.changes - modules
        if (chunk.defs | changes) & needed:
            kept.insert(0, chunk)
            # A change in place still needs the code that made the value.
            needed = (needed - chunk.defs) | chunk.uses | changes

    handles = {
        name: code
        for name, code in _handle_calls(calls[:index]).items()
        if name in needed
    }
    convert = _rows_conversion() if handles else None
    imports = list(
        dict.fromkeys(line for chunk in chunks.values() for line in chunk.imports)
    )
    if convert and convert[0] and any(_ROWS_MARK in c for c in handles.values()):
        imports.append(convert[0])
    sections = [
        "\n".join(imports),
        "\n".join(
            f"{name} = {_as_rows_frame(code, convert)}"
            for name, code in handles.items()
        ),
        *(chunk.body for chunk in kept),
    ]
    return "\n\n".join(section for section in sections if section)


def _succeeded(result: ContentToolResult | None) -> bool:
    """Whether a call ran to the end, so later code can count on it."""
    if result is None or result.error is not None:
        return False
    return not any(
        line.startswith(("Error: ", "Traceback (most recent call last)"))
        for line in _result_text(result).splitlines()
    )


def _result_text(result: ContentToolResult) -> str:
    value = result.value
    if isinstance(value, str):
        return value
    items = value if isinstance(value, list) else [value]
    return "\n".join(item.text for item in items if isinstance(item, ContentText))


def _chunk(code: str) -> _Chunk | None:
    """What a call's code defines and uses, its imports, and the rest of it."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    lines = code.splitlines()
    imports: list[str] = []
    modules: set[str] = set()
    dropped: set[int] = set()
    defs: set[str] = set()
    uses: set[str] = set()
    changes: set[str] = set()
    rest: list[ast.stmt] = []
    for statement in tree.body:
        if isinstance(statement, (ast.Import, ast.ImportFrom)):
            imports.append(ast.get_source_segment(code, statement) or "")
            modules |= {
                (alias.asname or alias.name).split(".")[0] for alias in statement.names
            }
            end = statement.end_lineno or statement.lineno
            dropped.update(range(statement.lineno, end + 1))
            continue
        rest.append(statement)
        defs |= _defs(statement)
        changes |= _changes(statement)
        uses |= {
            node.id
            for node in ast.walk(statement)
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
        }
    shares_line = any(
        line in dropped
        for statement in rest
        for line in range(statement.lineno, (statement.end_lineno or 0) + 1)
    )
    if shares_line:
        # An import shares a line with other code, so the rest is kept
        # statement by statement.
        body = "\n".join(ast.get_source_segment(code, s) or "" for s in rest)
    else:
        body = "\n".join(
            line for number, line in enumerate(lines, start=1) if number not in dropped
        ).strip()
    return _Chunk(
        defs=defs,
        uses=uses,
        imports=imports,
        body=body,
        changes=changes,
        modules=modules,
    )


def _changes(statement: ast.stmt) -> set[str]:
    """The variable a statement's own method call may change in place."""
    if not isinstance(statement, ast.Expr) or not isinstance(statement.value, ast.Call):
        return set()
    func = statement.value.func
    if not isinstance(func, ast.Attribute):
        return set()
    root = func.value
    while isinstance(root, (ast.Subscript, ast.Attribute)):
        root = root.value
    return {root.id} if isinstance(root, ast.Name) else set()


def _defs(statement: ast.stmt) -> set[str]:
    """Names a statement binds, leaving out those local to a function."""
    if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return {statement.name}
    names: set[str] = set()
    stack: list[ast.AST] = [statement]
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        # `frame["x"] = ...` and `frame.x = ...` change `frame`.
        elif isinstance(node, (ast.Subscript, ast.Attribute)) and isinstance(
            node.ctx, ast.Store
        ):
            root = node.value
            while isinstance(root, (ast.Subscript, ast.Attribute)):
                root = root.value
            if isinstance(root, ast.Name):
                names.add(root.id)
        stack.extend(ast.iter_child_nodes(node))
    return names


# Marks the handle code whose result `run_python` received as rows made a frame.
_ROWS_MARK = "\0rows"


def _rows_conversion() -> tuple[str, str] | None:
    """The import and call that make an Arrow table the frame type rows become.

    A query's rows reach `run_python` as the frame type the app can build,
    while `commons` answers with an Arrow table.
    """
    for library, convert in (
        ("pandas", "{}.to_pandas()"),
        ("polars", "pl.from_arrow({})"),
    ):
        try:
            importlib.import_module(library)
        except ImportError:
            continue
        return ("import polars as pl" if library == "polars" else "", convert)
    return None


def _as_rows_frame(code: str, convert: tuple[str, str] | None) -> str:
    if _ROWS_MARK not in code:
        return code
    code = code.replace(_ROWS_MARK, "")
    return code if convert is None else convert[1].format(code)


def _handle_calls(calls: Sequence[_ToolCall]) -> dict[str, str]:
    """The handles earlier calls made available, as the code behind each."""
    out: dict[str, str] = {}
    for call in calls:
        if call.result is None:
            continue
        match = _HANDLE.search(_result_text(call.result))
        if match is None:
            continue
        arguments = _arguments(call.request)
        name = call.request.name
        if name == "run_sql":
            code = _sql_call_code(arguments)
        else:
            code = _trusted_call_code(name, arguments)
        # A measure's own value is kept as it is; the rest are rows.
        out[match.group(1)] = code if name == "call_measure" else code + _ROWS_MARK
    return out


def plot_code_title(code: str) -> str | None:
    """The one title ``code`` gives its plot, if it sets exactly one.

    Code that sets several titles likely draws several plots, and which is
    whose isn't known, so none gets one.
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    titles: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = (
            func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        )
        keywords = {k.arg: k.value for k in node.keywords if k.arg}
        if name in _TITLE_CALLS:
            arg = node.args[0] if node.args else keywords.get("label")
        elif name == "labs":
            arg = keywords.get("title")
        else:
            continue
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            titles.append(arg.value)
    unique = list(dict.fromkeys(titles))
    return unique[0] if len(unique) == 1 else None
