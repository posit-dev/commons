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
    imports: list[tuple[str, set[str]]]
    body: str
    # Names a method call may change in place, such as `df.dropna(inplace=True)`.
    changes: set[str] = field(default_factory=set)
    # Names the imports bind, which are modules rather than data.
    modules: set[str] = field(default_factory=set)
    # Names bound on every path through the call, unlike one set in an `if`.
    definite: set[str] = field(default_factory=set)


def _run_python_slice(calls: list[_ToolCall], index: int) -> str | None:
    """The code behind a plot, with only the earlier code it depends on.

    Walking back from the plot's code, an earlier call is kept when it defines
    or changes something a kept call uses. Results available as ``r1``,
    ``r2``, and so on become the calls that produced them.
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
            needed = (needed - chunk.definite) | chunk.uses | changes

    handles = {
        name: handle
        for name, handle in _handle_calls(calls[:index]).items()
        if name in needed
    }
    library = _rows_library() if any(h.rows for h in handles.values()) else None
    # Only the imports the kept code uses, in the order they were first made.
    used = {name for chunk in kept for name in chunk.uses}
    # Future and star imports change code without naming what it uses.
    imports = list(
        dict.fromkeys(
            line
            for future in (True, False)
            for chunk in chunks.values()
            for line, bound in chunk.imports
            if ("__future__" in bound) is future
            and (bound & used or bound & {"*", "__future__"})
        )
    )
    if library == "polars":
        imports.append("import polars")
    sections = [
        "\n".join(imports),
        "\n".join(f"{name} = {h.code(library)}" for name, h in handles.items()),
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
    """What a call's code defines, changes, and uses, its imports, and the rest."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    lines = code.splitlines()
    imports: list[tuple[str, set[str]]] = []
    modules: set[str] = set()
    dropped: set[int] = set()
    defs: set[str] = set()
    definite: set[str] = set()
    uses: set[str] = set()
    changes: set[str] = set()
    rest: list[ast.stmt] = []
    for statement in tree.body:
        if isinstance(statement, (ast.Import, ast.ImportFrom)):
            bound = {
                (alias.asname or alias.name).split(".")[0] for alias in statement.names
            }
            if (
                isinstance(statement, ast.ImportFrom)
                and statement.module == "__future__"
            ):
                bound = {"__future__"}
            imports.append((ast.get_source_segment(code, statement) or "", bound))
            modules |= bound
            end = statement.end_lineno or statement.lineno
            dropped.update(range(statement.lineno, end + 1))
            continue
        rest.append(statement)
        # A name the call defined before this statement isn't needed from
        # earlier code.
        # `x += 1` reads `x` as well.
        uses |= {
            node.id
            for node in ast.walk(statement)
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
        } - definite
        uses |= {
            node.target.id
            for node in ast.walk(statement)
            if isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name)
        } - definite
        # A change to a name the call made earlier needs no earlier code.
        changes |= _changes(statement) - definite
        bound = _defs(statement)
        defs |= bound
        if isinstance(statement, _DEFINITE):
            definite |= bound
    shares_line = any(
        line in dropped
        for statement in rest
        for line in range(_first_line(statement), (statement.end_lineno or 0) + 1)
    )
    if shares_line:
        # An import shares a line with other code, so the rest is kept
        # statement by statement.
        body = "\n".join(_source(code, statement) for statement in rest)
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
        definite=definite,
    )


def _first_line(statement: ast.stmt) -> int:
    decorators = getattr(statement, "decorator_list", [])
    return min([statement.lineno, *(d.lineno for d in decorators)])


def _source(code: str, statement: ast.stmt) -> str:
    """A statement's code, with its decorators."""
    decorators = getattr(statement, "decorator_list", [])
    return "\n".join(
        [
            *(f"@{ast.get_source_segment(code, d)}" for d in decorators),
            ast.get_source_segment(code, statement) or "",
        ]
    )


# Statements that bind their names on every path. Any other statement may
# bind a name only in a branch, such as an `if` inside a `with`.
_DEFINITE = (
    ast.Assign,
    ast.AnnAssign,
    ast.AugAssign,
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
    ast.Expr,
)

# Methods often called on their own line only to show or write out a value.
_DISPLAYS = {"head", "tail", "info", "describe", "show", "plot", "hist", "boxplot"}
_OUTPUTS = ("to_", "save", "write_")

# Methods that change the object they are called on, such as a list or a buffer.
_MUTATORS = {
    "write",
    "append",
    "extend",
    "insert",
    "remove",
    "pop",
    "clear",
    "update",
    "sort",
    "reverse",
    "setdefault",
    "add",
    "discard",
}


def _changes(statement: ast.stmt) -> set[str]:
    """The variables a statement changes in place, outside any function it defines.

    `x += 1` changes `x`, as does a method that changes its object, such as
    `items.append(1)` or `df.dropna(inplace=True)`. A method call made as a
    statement of its own, such as `values.difference_update(other)`, is taken
    to change its object, since its result is not used, unless it is one that
    only shows or writes out a value, such as `df.head()` or `df.to_csv(path)`.
    """
    names: set[str] = set()
    stack: list[ast.AST] = [statement]
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        target = None
        if isinstance(node, ast.AugAssign):
            target = node.target
        elif (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
            # `df.plot.bar()` only shows `df`.
            and not _attributes(node.value.func) & _DISPLAYS
            and not node.value.func.attr.startswith(_OUTPUTS)
        ):
            target = node.value.func.value
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            inplace = any(
                k.arg == "inplace"
                and isinstance(k.value, ast.Constant)
                and k.value.value is True
                for k in node.keywords
            )
            if inplace or node.func.attr in _MUTATORS:
                target = node.func.value
        while isinstance(target, (ast.Subscript, ast.Attribute)):
            target = target.value
        if isinstance(target, ast.Name):
            names.add(target.id)
        stack.extend(ast.iter_child_nodes(node))
    return names


def _attributes(node: ast.expr) -> set[str]:
    """The attributes along ``node``, such as ``plot`` and ``bar`` in ``df.plot.bar``."""
    names: set[str] = set()
    while isinstance(node, (ast.Subscript, ast.Attribute)):
        if isinstance(node, ast.Attribute):
            names.add(node.attr)
        node = node.value
    return names


def _defs(statement: ast.stmt) -> set[str]:
    """Names a statement binds anew, leaving out those local to a function."""
    if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return {statement.name}
    names: set[str] = set()
    stack: list[ast.AST] = [statement]
    while stack:
        node = stack.pop()
        # A function or class defined in a block binds its name, and
        # nothing in its body.
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
            continue
        if isinstance(node, ast.Lambda):
            continue
        if isinstance(node, ast.AugAssign):
            # `x += 1` needs the `x` made before it.
            stack.append(node.value)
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


_CAP = re.compile(r"Only the first ([0-9,]+) rows are stored")


@dataclass(frozen=True)
class _Handle:
    """The call behind a handle, and how `run_python` received its value."""

    call: str
    # Query rows, which reach `run_python` as the frame type the app can build.
    rows: bool = False
    # What the handle kept of a measure's value: the plot's or table's data.
    attribute: str = ""
    # How many rows the handle kept, when it kept only some.
    cap: int | None = None

    def code(self, library: str | None) -> str:
        code = self.call
        if not self.rows:
            code += self.attribute
            return code if self.cap is None else f"{code}.head({self.cap})"
        # Rows are cut while they are still an Arrow table, before conversion.
        if self.cap is not None:
            code = f"{code}.slice(0, {self.cap})"
        if library == "pandas":
            return f"{code}.to_pandas()"
        if library == "polars":
            return f"polars.from_arrow({code})"
        return code


def _rows_library() -> str | None:
    """The frame library query rows become in `run_python`, as `rows_frame` picks."""
    for library in ("pandas", "polars"):
        try:
            importlib.import_module(library)
        except ImportError:
            continue
        return library
    return None


def _handle_calls(calls: Sequence[_ToolCall]) -> dict[str, _Handle]:
    """The handles earlier calls made available, and the code behind each."""
    out: dict[str, _Handle] = {}
    for call in calls:
        if call.result is None:
            continue
        text = _result_text(call.result)
        match = _HANDLE.search(text)
        if match is None:
            continue
        arguments = _arguments(call.request)
        name = call.request.name
        cap = _CAP.search(text)
        limit = int(cap.group(1).replace(",", "")) if cap else None
        if name == "run_sql":
            out[match.group(1)] = _Handle(
                _sql_call_code(arguments), rows=True, cap=limit
            )
        elif name == "call_measure":
            # A plot or styled table keeps its data as the handle.
            shown = _result_html(call.result)
            attribute = (
                "._tbl_data"
                if "commons-measure-gt-table" in shown
                else ".data"
                if "commons-measure-plot" in shown
                else ""
            )
            out[match.group(1)] = _Handle(
                _trusted_call_code(name, arguments), attribute=attribute, cap=limit
            )
        else:
            out[match.group(1)] = _Handle(
                _trusted_call_code(name, arguments), rows=True, cap=limit
            )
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
