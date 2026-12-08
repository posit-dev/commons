"""The commons: a team's data sources, semantic layer, and context layer.

Code calls a `Commons` object directly, without a model, and `Agent` builds an
agent around one. `pkg-r/R/commons.R` holds the R object.
"""

from __future__ import annotations

import inspect
import re
import textwrap
import warnings
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

import pyarrow as pa
from chatlas import Chat, ContentToolResult

from ._backends import DuckDBBackend, EngineBackend
from ._context_layer import ContextLayer, augment_context_layer
from ._data_source import DataSource
from ._definitions import Registry, build_registry
from ._measures import Measure, SemanticLayer, resolve_injections, semantic_layer
from ._pool import WHERE_OPERATORS, run_calculation, run_metrics, search_pool_text
from ._prompt import check_instructions, read_instructions
from ._semantic_models import SemanticRegistry, semantic_registry
from ._sql_guard import check_query

if TYPE_CHECKING:
    from ._agent import Agent

__all__ = ["SOLE_SOURCE", "Commons", "parse_where"]

# The label a lone source is filed under. An agent with one source never shows
# the model a `source` argument and never labels its prompt sections, so this
# is only what the object's own bookkeeping keys on.
SOLE_SOURCE = "data"

# Frozen and empty, so every commons built without a semantic layer can share it.
_NO_MEASURES = semantic_layer()

# The stacklevel that reaches whoever called Commons(), from __new__.
_CALLER = 2


class Commons:
    """A team's trusted calculations and context, callable without a model.

    `Commons` gathers data sources, a semantic layer, and a context layer
    into one object. Code can call its methods directly, and `Agent` builds
    an agent around it.

    `data_sources` is a `DataSource`, or a mapping of name to `DataSource`;
    a measure can take a named source's connection as an argument named
    after it. `instructions` is extra text, as a string or the path to a text
    or Markdown file. It is shown at the end of the object's overview, and an
    agent places it under an `## Additional instructions` heading at the end
    of its system prompt.

    The methods:

    * `search(query)` searches trusted calculations.
    * `measure(name, arguments)` runs a measure and returns its value.
    * `metrics(metrics, dimensions, filters, where, arguments, source)`
      computes governed metrics. `where` takes simple conditions on
      documented columns, either as a string like
      `"project = 'chatlas' AND date >= '2026-06-01'"` or as a list of
      `(column, op, value)` triples.
    * `calculation(name, arguments, source)` runs an exact trusted query.
    * `context(query)` searches trusted context.
    * `describe(table, source)` describes a table.
    * `run_sql(query, source)` runs a read-only query. Governed definitions
      can be written as `{{name}}` tokens (or `{{table::name}}` when
      qualification is needed), and each expands to its compiled SQL before
      the query runs.

    `metrics()`, `calculation()`, and `run_sql()` return a `pyarrow.Table`;
    call its `to_pandas()` or pass it to `polars.from_arrow()` for a data
    frame. `run_sql()` refuses queries that write, but that check is not a
    security boundary: code running in the same process can reach the
    connections behind the object. Connect with a read-only role.

    Construction raises a TypeError if an entry of `data_sources` is not a
    `DataSource` or a layer is not the layer its argument claims; a
    ValueError if `data_sources` names no source or a measure asks for an
    injection no named source can fill; and a FileNotFoundError if
    `instructions` names a file that does not exist.

    Before commons 0.2.0, `Commons(client, ...)` built the agent itself. That
    form still returns an agent, with a `FutureWarning`; use `Agent` instead.
    """

    def __new__(cls, *args: Any, **kwargs: Any) -> Any:
        if _is_legacy_call(args, kwargs):
            return _legacy_agent(*args, **kwargs)
        return super().__new__(cls)

    def __init__(
        self,
        *,
        data_sources: DataSource | Mapping[str, DataSource],
        semantic_layer: SemanticLayer | None = None,
        context_layer: ContextLayer | None = None,
        instructions: str | None = None,
    ) -> None:
        sources = _as_data_sources(data_sources)
        if context_layer is not None and not isinstance(context_layer, ContextLayer):
            raise TypeError(
                "context_layer must be a ContextLayer from commons.context_layer(), "
                f"or None, not {type(context_layer).__name__}."
            )
        if semantic_layer is None:
            semantic_layer = _NO_MEASURES
        if not isinstance(semantic_layer, SemanticLayer):
            raise TypeError(
                "semantic_layer must be a SemanticLayer from "
                f"commons.semantic_layer(), or None, not "
                f"{type(semantic_layer).__name__}."
            )
        check_instructions(instructions)

        self._sources = sources
        self._named = not isinstance(data_sources, DataSource)
        self._semantic_layer = semantic_layer
        self._measures: Mapping[str, Measure] = semantic_layer.measures
        self._has_context_layer = context_layer is not None
        self._own_context_layer = context_layer
        self._augmented: tuple[tuple[Any, ...], ContextLayer | None] | None = None
        self._definitions: Registry = build_registry(sources)
        # Read now, so the text cannot change or vanish before an agent uses it.
        self._instructions = read_instructions(instructions)
        # The injectables side stays here because it is the only part that
        # knows what a DataSource is: a measure asks for a source by name and
        # receives whatever that source is queried through.
        self._injections = resolve_injections(
            self._measures, _measure_injectables(data_sources, sources)
        )

    def __repr__(self) -> str:
        return _overview(self)

    # ---- methods --------------------------------------------------------

    @property
    def _context_layer(self) -> ContextLayer | None:
        """The context layer with each source's prose, as the sources are now.

        A warehouse's semantic models can load after construction, and each
        adds retrieval text, so the layer is rebuilt when that set changes.
        """
        loaded = tuple(
            (name, tuple(source.semantic_models))
            for name, source in self._sources.items()
        )
        if self._augmented is None or self._augmented[0] != loaded:
            layer = augment_context_layer(
                self._own_context_layer, self._sources.values()
            )
            self._augmented = (loaded, layer)
        return self._augmented[1]

    def search(self, query: str) -> str:
        """Search trusted calculations, and say how to run each one found."""
        return search_pool_text(
            self._measures,
            self._definitions,
            query,
            self._source_names(),
            self._semantic(),
            methods=True,
        )

    def measure(self, name: str, arguments: Mapping[str, Any] | None = None) -> Any:
        """Run a measure and return its value."""
        record = self._measures.get(name)
        if record is None:
            available = (
                f"Measures: {', '.join(self._measures)}."
                if self._measures
                else "There are no measures."
            )
            raise ValueError(f"No measure named {name!r}. {available}")
        args = record.validate_args(dict(arguments or {}))
        injected = self._injections.get(name, {})
        for argument in injected:
            source = self._sources.get(argument)
            if source is not None:
                source.ensure_loaded()
        value = record.func(**args, **injected)
        if not isinstance(value, ContentToolResult):
            return value
        if value.error is not None:
            raise RuntimeError(
                f"Measure {name!r} reported an error: {value.error}"
            ) from (value.error if isinstance(value.error, BaseException) else None)
        return value.value

    def metrics(
        self,
        metrics: str | Sequence[str],
        dimensions: Sequence[str] | None = None,
        filters: Sequence[str] | None = None,
        where: Any = None,
        arguments: Mapping[str, Any] | None = None,
        source: str | None = None,
    ) -> pa.Table:
        """Compute governed metrics, optionally grouped and filtered."""
        label, resolved = self._source(source)
        run = run_metrics(
            self._definitions,
            resolved,
            label,
            [metrics] if isinstance(metrics, str) else list(metrics),
            None if dimensions is None else list(dimensions),
            None if filters is None else list(filters),
            parse_where(where),
            arguments,
            methods=True,
        )
        return _as_table(run.rows)

    def calculation(
        self,
        name: str,
        arguments: Mapping[str, Any] | None = None,
        source: str | None = None,
    ) -> pa.Table:
        """Run an exact trusted query."""
        label, _ = self._source(source)
        rows, _, _ = run_calculation(self._sources, label, name, arguments)
        return _as_table(rows)

    def context(self, query: str) -> str:
        """Search trusted context."""
        layer = self._context_layer
        if layer is None:
            return "No context layer is configured."
        hits = layer.search(query)
        return "\n\n---\n\n".join(hits) if hits else f'No context found for "{query}".'

    def describe(self, table: str, source: str | None = None) -> str:
        """Describe a table or semantic model."""
        from ._tools import FirstTouch, describe_table_text

        label, resolved = self._source(source)
        return describe_table_text(resolved, label, table, FirstTouch())

    def run_sql(self, query: str, source: str | None = None) -> pa.Table:
        """Run a read-only query, with governed definitions expanded."""
        from ._definitions import expand_tokens

        label, resolved = self._source(source)
        expanded, _ = expand_tokens(query, self._definitions.for_source(label))
        # query() checks too; this attributes a refusal to run_sql().
        check_query(expanded, dialect=resolved.backend.dialect())
        return _as_table(resolved.query(expanded))

    # ---- internals ------------------------------------------------------

    def _semantic(self) -> SemanticRegistry:
        # Built on each call: another agent may have read a model since.
        return semantic_registry(self._sources)

    def _source_names(self) -> tuple[str, ...]:
        return tuple(self._sources) if len(self._sources) > 1 else ()

    def _source(self, name: str | None) -> tuple[str, DataSource]:
        from ._tools import resolve_source

        return resolve_source(self._sources, name)


# ---- the old call form ----------------------------------------------------


def _is_legacy_call(args: tuple[Any, ...], kwargs: Mapping[str, Any]) -> bool:
    """Before 0.2.0, Commons() took a client first and returned the agent."""
    return "client" in kwargs or (bool(args) and isinstance(args[0], Chat))


_LEGACY_LAYERS = ("data_sources", "semantic_layer", "context_layer")


def _legacy_agent(
    client: Chat,
    data_sources: DataSource | Mapping[str, DataSource] | None = None,
    semantic_layer: SemanticLayer | None = None,
    context_layer: ContextLayer | None = None,
    *,
    instructions: str | None = None,
    **agent_options: Any,
) -> Agent:
    from ._agent import Agent

    warnings.warn(
        "Commons(client, ...) was deprecated in commons 0.2.0. Build the "
        "commons with Commons(data_sources=...), then pass it to "
        "Agent(client, commons=commons).",
        FutureWarning,
        stacklevel=_CALLER + 1,
    )
    if data_sources is None:
        raise TypeError("Commons() is missing its data_sources.")
    commons = Commons(
        data_sources=data_sources,
        semantic_layer=semantic_layer,
        context_layer=context_layer,
        instructions=instructions,
    )
    return Agent(client, commons=commons, **agent_options)


def _as_table(rows: list[dict[str, Any]]) -> pa.Table:
    """Rows as an Arrow table, keeping the result's columns when it has no rows."""
    if rows:
        return pa.Table.from_pylist(rows)
    columns = getattr(rows, "columns", [])
    # From arrays, so a repeated column name keeps both columns.
    return pa.Table.from_arrays([pa.array([], pa.null()) for _ in columns], columns)


# ---- where ----------------------------------------------------------------

_WHERE_CONDITION = re.compile(
    r"\s*(?:\"([A-Za-z_][A-Za-z0-9_]*)\"|([A-Za-z_][A-Za-z0-9_]*))"
    r"\s*(<=|>=|!=|<>|=|<|>)\s*"
    r"('(?:[^']|'')*'|-?[0-9]+(?:\.[0-9]+)?)"
    r"(?:\s+(?i:AND)\s+(?=\S)|\s*$)"
)


def parse_where(where: Any) -> list[dict[str, Any]] | None:
    """`where` as triples, from the shapes a caller writes first.

    A string reads as `column op value` conditions joined by AND. A value in
    single quotes stays a string, so `'001'` is not the number 1. A sequence
    of three plain values is one triple, and a sequence of sequences is
    several. Mappings pass through.
    """
    if where is None:
        return None
    if isinstance(where, str):
        return _parse_where_string(where)
    if isinstance(where, Mapping):
        return [dict(where)]
    if not isinstance(where, Sequence):
        raise _where_error()
    entries = list(where)
    if len(entries) == 3 and not any(_is_entry(entry) for entry in entries):
        entries = [entries]
    triples = []
    for entry in entries:
        if isinstance(entry, Mapping):
            triples.append(dict(entry))
        elif _is_entry(entry) and len(entry) == 3:
            column, op, value = entry
            triples.append({"column": column, "op": op, "value": value})
        else:
            raise _where_error()
    return triples


def _is_entry(value: Any) -> bool:
    return isinstance(value, Mapping) or (
        isinstance(value, Sequence) and not isinstance(value, str)
    )


def _parse_where_string(where: str) -> list[dict[str, Any]]:
    rest = where
    triples = []
    while rest.strip():
        match = _WHERE_CONDITION.match(rest)
        if match is None:
            raise _where_error()
        quoted_column, column, op, value = match.groups()
        quoted = value.startswith("'")
        if quoted:
            value = value[1:-1].replace("''", "'")
        triples.append(
            {
                "column": quoted_column or column,
                "op": "!=" if op == "<>" else op,
                "value": value,
                "quoted": quoted,
            }
        )
        rest = rest[match.end() :]
    return triples


def _where_error() -> ValueError:
    return ValueError(
        "`where` must be simple conditions on documented columns. Pass a string "
        "like \"project = 'chatlas' AND date >= '2026-06-01'\", or a list of "
        "(column, op, value) triples. Operators: "
        f"{', '.join(WHERE_OPERATORS)}, joined by AND."
    )


# ---- the overview ---------------------------------------------------------

_RUNNERS = ("measure", "metrics", "calculation")
_HIDDEN = {"__init__", "__new__", "__repr__"}


def _overview(commons: Commons) -> str:
    """What the object holds, and how to use it, for a person or a model."""
    sources = commons._sources
    tables = [table for source in sources.values() for table in source.tables]
    semantic = commons._semantic()
    n_metrics = sum(
        1 for record in commons._definitions.records if record.kind == "metric"
    ) + sum(1 for row in semantic.members if row.kind == "metric")
    measures = [
        f"  - {name}: {record.description}"
        for name, record in commons._measures.items()
    ]
    # A model not read yet may hold metrics and trusted queries.
    n_unread = sum(
        1
        for source in sources.values()
        for label in source.semantic_stubs
        if label not in source.semantic_models
    )
    has = dict(
        zip(
            _RUNNERS,
            (
                bool(measures),
                n_metrics > 0 or n_unread > 0,
                bool(semantic.calculations) or n_unread > 0,
            ),
        )
    )
    runners = [name for name in _RUNNERS if has[name]]
    has_context = commons._context_layer is not None
    hidden = {name for name in _RUNNERS if not has[name]}
    if not has_context:
        hidden.add("context")

    lines = [
        "<commons>",
        (
            f"Sources: {', '.join(sources) if commons._named else '1 unnamed'}. "
            f"Tables: {', '.join(tables) if tables else 'none listed'}."
        ),
    ]
    if measures:
        lines += ["Measures:", *measures]
    if n_metrics:
        lines.append(f"Governed metrics: {n_metrics}. Find them with `.search()`.")
    if semantic.calculations:
        lines.append(
            f"Exact trusted queries: {len(semantic.calculations)}. "
            "Find them with `.search()`."
        )
    if n_unread:
        lines.append(
            f"Semantic models not read yet: {n_unread}. Find them with `.search()`."
        )
    if commons._has_context_layer:
        lines.append("Business context is available.")
    instructions = commons._instructions
    if instructions:
        lines += ["Instructions:", textwrap.indent(instructions, "  ")]
    lines += ["Methods:", *_method_signatures(hidden)]

    guidance = []
    if runners:
        run_with = _either([f"`.{name}()`" for name in runners])
        guidance += [
            "Before writing your own analysis code or SQL, look for existing",
            f"code with `.search()` and run it with {run_with}.",
        ]
        if has_context:
            guidance.append(
                'When none fits, check `.context("your query")` for guidance '
                "on the approach."
            )
    elif has_context:
        guidance.append(
            "Before writing your own analysis code or SQL, check "
            '`.context("your query")` for guidance on the approach.'
        )
    guidance.append(
        "Say in your answer which numbers came from trusted calculations and "
        "which didn't."
    )
    intro = "This object provides access to trusted code and context."
    lines += textwrap.wrap(" ".join([intro, *guidance]), width=80)
    return "\n".join(lines)


def _either(names: list[str]) -> str:
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return f"{names[0]} or {names[1]}"
    return f"{', '.join(names[:-1])}, or {names[-1]}"


def _method_signatures(hidden: set[str]) -> list[str]:
    """Each public method as a caller writes it; ones with nothing to run are hidden."""
    lines = []
    for name, method in vars(Commons).items():
        if name.startswith("_") or name in hidden or not callable(method):
            continue
        parameters = list(inspect.signature(method).parameters.values())[1:]
        args = [
            p.name
            if p.default is inspect.Parameter.empty
            else f"{p.name}={p.default!r}"
            for p in parameters
        ]
        lines.append(f"  .{name}({', '.join(args)})")
    return lines


# ---- data sources ---------------------------------------------------------


def _as_data_sources(
    data_sources: DataSource | Mapping[str, DataSource],
) -> dict[str, DataSource]:
    if isinstance(data_sources, DataSource):
        return {SOLE_SOURCE: data_sources}
    if not isinstance(data_sources, Mapping):
        raise TypeError(
            "data_sources must be a DataSource from commons.data_source(), or a "
            f"mapping of name to DataSource, not {type(data_sources).__name__}."
        )
    if not data_sources:
        raise ValueError("data_sources must name at least one DataSource.")
    wrong = [
        name
        for name, source in data_sources.items()
        if not isinstance(source, DataSource)
    ]
    if wrong:
        raise TypeError(
            f"Every entry in data_sources must be a DataSource from "
            f"commons.data_source(); {', '.join(sorted(wrong))} "
            f"{'is' if len(wrong) == 1 else 'are'} not."
        )
    return dict(data_sources)


# A measure can take a named source's connection as an argument named after
# the source. A lone source passed on its own has no name to be asked for, so
# it offers nothing to inject, as in pkg-r/R/commons.R.
def _measure_injectables(
    data_sources: DataSource | Mapping[str, DataSource],
    sources: Mapping[str, DataSource],
) -> dict[str, Any]:
    if isinstance(data_sources, DataSource):
        return {}
    return {name: _connection(source) for name, source in sources.items()}


def _connection(source: DataSource) -> Any:
    """What a measure queries a source through.

    The engine for a caller's database and the DuckDB connection for the
    in-process one commons builds, which is what each was queried through
    before it reached the measure.
    """
    backend = source.backend
    if isinstance(backend, EngineBackend):
        return backend.engine
    if isinstance(backend, DuckDBBackend):
        return backend.connection
    raise TypeError(f"No connection to inject for a {type(backend).__name__}.")
