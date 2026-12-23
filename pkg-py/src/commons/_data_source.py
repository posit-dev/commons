"""The set of tables available to a commons agent.

``DataSource`` is a dataclass rather than a pydantic model (D8): its checks run
against live external state, which pydantic cannot express. Validation lives in
the constructor functions, which is where a bad argument can still be named.
"""

from __future__ import annotations

import string
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import sqlalchemy

from . import _duckdb
from ._backends import Backend, DuckDBBackend, EngineBackend
from ._frames import is_frame
from ._sql_guard import check_query, is_single_select
from ._tracing import commons_span

if TYPE_CHECKING:
    from ._catalog import Manifest, Relation, SessionSnapshot
    from ._data_dictionary import DataDictionary
    from ._semantic_models import SemanticModel, SemanticStub

__all__ = ["DataSource", "TableId", "data_source", "list_tables"]

# DuckDB's catalog error names the relation it could not find. Each pending
# label is tested against the whole phrase rather than the name being parsed
# out of it, because a label may itself contain the trailer and there would be
# no way to tell where the name ended.
_MISSING_PREFIX = "Catalog Error: Table with name "
_MISSING_SUFFIX = " does not exist"

# DuckDB folds identifiers over ASCII only, so "Ä" and "ä" are two tables
# while "sales" and "SALES" are one. Python's casefold() is broader (it maps
# "ß" to "ss") and would merge names DuckDB keeps apart.
_ASCII_FOLD = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def _fold(name: str) -> str:
    return name.translate(_ASCII_FOLD)


def _with_compiled_definitions(source: DataSource) -> DataSource:
    """Lower a dictionary's governed definitions, once construction is done.

    The dialect and the final table set are only known here, which is why
    lowering waits for them. It runs at the end of every constructor rather
    than in `data_source()`, so that a source built through a constructor
    directly carries its definitions instead of silently dropping them. A
    warehouse source folds its catalog listing into the authored dictionary,
    so the one to compile against is the source's, not the one passed in.
    """
    if source.dictionary is not None:
        from ._definitions import attach_compiled_definitions

        attach_compiled_definitions(
            source.dictionary,
            source.dialect(),
            set(source.tables),
            source.definition_bindings,
        )
    return source


@dataclass(frozen=True)
class TableId:
    """A table's identity, qualified as far as the backend has levels.

    Warehouses name a table `catalog.schema.table`, so the components are
    kept apart rather than folded into one string. Folding them means quoting
    `ANALYTICS.PUBLIC` as a single identifier, which names a schema with a dot
    in it rather than a catalog and a schema.
    """

    table: str
    schema: str | None = None
    catalog: str | None = None

    def __post_init__(self) -> None:
        if self.catalog is not None and self.schema is None:
            raise ValueError(
                "A TableId with a catalog needs a schema: there is no level "
                "between them to leave out."
            )

    @property
    def parts(self) -> list[str]:
        """The components, outermost first."""
        return [
            part for part in (self.catalog, self.schema, self.table) if part is not None
        ]

    @property
    def label(self) -> str:
        """The name the agent uses for this table."""
        return ".".join(self.parts)


@dataclass
class _PendingPins:
    """The deferred-read state a board source carries.

    Shared by every alias of the source, so a read through one is seen by all.
    A pin leaves `pins` only after a successful read, which is what makes a
    failure surface to the caller and get retried on the next touch.
    """

    board: Any
    pins: dict[str, str]


@dataclass
class DataSource:
    """Tables an agent can query, and the dictionary that describes them."""

    backend: Backend
    tables: list[str]
    table_ids: dict[str, TableId] = field(default_factory=dict)
    pending: _PendingPins | None = None
    dictionary: DataDictionary | None = None
    # Set only for a warehouse source: what its catalog reported, what is
    # known about access to each relation, the connection identity all of
    # that was decided for, and how the merge re-keyed authored names onto
    # the warehouse's own.
    relations: dict[str, Relation] | None = None
    manifest: Manifest | None = None
    session: SessionSnapshot | None = None
    definition_bindings: dict[str, Any] | None = None
    # A warehouse's own semantic models, by label: read ones, and ones listed
    # but not read until they are inspected or used.
    semantic_models: dict[str, SemanticModel] = field(default_factory=dict)
    semantic_stubs: dict[str, SemanticStub] = field(default_factory=dict)

    @classmethod
    def from_frames(cls, **frames: Any) -> DataSource:
        """Load named data frames into a locked-down in-process DuckDB."""
        return cls._from_frames(frames, None)

    @classmethod
    def _from_frames(
        cls, frames: dict[str, Any], dictionary: DataDictionary | None
    ) -> DataSource:
        with commons_span(
            "commons_data_source_create", {"commons.data_source.kind": "frames"}
        ):
            _check_named_frames(frames)
            _check_labels_distinct(list(frames))
            with commons_span(
                "commons_data_source_load_frames",
                {"commons.data_source.n_tables": len(frames)},
            ):
                con = _duckdb.connect()
                for position, (name, frame) in enumerate(frames.items()):
                    # The registered relation gets a generated name rather than one
                    # derived from the caller's, so nothing user-supplied is ever
                    # spliced into SQL unquoted.
                    staging = f"_commons_input_{position}"
                    con.register(staging, frame)
                    con.execute(
                        f"CREATE TABLE {_duckdb.quote_identifier(name)} AS SELECT * FROM {staging}"
                    )
                    con.unregister(staging)
                _duckdb.lock_down(con)

            tables = list(frames)
            source = cls(
                backend=DuckDBBackend(con),
                tables=tables,
                table_ids={name: TableId(table=name) for name in tables},
            )
            # Attached here rather than in the constructor, so this is where
            # the dictionary's definitions can be lowered.
            source.dictionary = dictionary
            return _with_compiled_definitions(source)

    @classmethod
    def from_engine(
        cls,
        engine: sqlalchemy.Engine,
        tables: Any = None,
        exclude: list[str] | None = None,
        dictionary: DataDictionary | None = None,
    ) -> DataSource:
        """Query a caller's database directly. Nothing is copied.

        A Snowflake or Databricks engine imports its catalog: the selection is
        resolved against the warehouse, access to it is verified for the
        current principal, and what it reports is folded into `dictionary`.

        With `tables` unset on any other backend, its own listing is taken as
        given: it reports what exists, so there is nothing to check and no
        round trip worth paying for.

        `exclude` takes unqualified object-name globs to drop from a
        warehouse catalog listing, such as `"TMP_*"`. Only a warehouse has a
        listing to drop from, so any other engine refuses it. A glob matches
        a semantic view by its own name, not by the tables it reads, so a
        view over an excluded table can still answer metric queries.

        On a warehouse `dictionary` is taken here because the catalog listing
        is folded into it during construction; on any other engine it is
        simply attached. Its governed definitions are lowered once the
        dialect and the final table set are known, at the end of
        construction.
        """
        from ._catalog._import import is_warehouse

        with commons_span(
            "commons_data_source_create", {"commons.data_source.kind": "connection"}
        ):
            backend = EngineBackend(engine)
            with commons_span("commons_data_source_list_tables") as listing:
                if is_warehouse(backend):
                    source = cls._from_warehouse(backend, tables, exclude, dictionary)
                else:
                    source = cls._from_listed_engine(
                        backend, tables, exclude, dictionary
                    )
                listing.set_attribute(
                    "commons.data_source.n_tables", len(source.tables)
                )
            return _with_compiled_definitions(source)

    @classmethod
    def _from_listed_engine(
        cls,
        backend: Backend,
        tables: Any,
        exclude: list[str] | None,
        dictionary: DataDictionary | None,
    ) -> DataSource:
        if exclude is not None:
            raise ValueError(
                "exclude selects out of a warehouse catalog listing, and is "
                f"supported only for Snowflake and Databricks. This engine is "
                f"{backend.dialect()}."
            )
        if tables is None:
            discovered = backend.list_tables()
            return cls(
                backend=backend,
                tables=discovered,
                table_ids={name: TableId(table=name) for name in discovered},
                dictionary=dictionary,
            )

        registry = normalize_table_registry(tables)
        _check_tables_exist(backend, registry)
        return cls(
            backend=backend,
            tables=list(registry),
            table_ids=registry,
            dictionary=dictionary,
        )

    @classmethod
    def _from_warehouse(
        cls,
        backend: Backend,
        tables: Any,
        exclude: list[str] | None,
        dictionary: DataDictionary | None,
    ) -> DataSource:
        from ._catalog._import import import_catalog

        imported = import_catalog(backend, tables, exclude, dictionary)
        return cls(
            backend=backend,
            tables=imported.tables,
            table_ids=imported.table_ids,
            dictionary=imported.dictionary,
            relations=imported.relations,
            manifest=imported.manifest,
            session=imported.session,
            definition_bindings=imported.definition_bindings,
            semantic_models=imported.semantic_models,
            semantic_stubs=imported.semantic_stubs,
        )

    @classmethod
    def from_board(
        cls, board: Any, tables: Any, dictionary: DataDictionary | None = None
    ) -> DataSource:
        """Expose a pins board's pins as tables, each read on first use.

        `dictionary` is taken here so that the argument survives the
        dispatcher; a board has no catalog listing to fold into it. Its
        governed definitions are lowered at the end of construction, once
        the dialect and the final table set are known.
        """
        if not isinstance(tables, dict):
            raise TypeError(
                "For a pins board, tables must be a mapping of table name to "
                f"pin name, got {type(tables).__name__}."
            )
        if not tables:
            raise ValueError("tables must name at least one pin.")

        with commons_span(
            "commons_data_source_create", {"commons.data_source.kind": "board"}
        ):
            with commons_span(
                "commons_data_source_list_pins",
                {"commons.data_source.n_tables": len(tables)},
            ):
                # One listing call validates every pin name, so a typo fails
                # construction rather than a conversation.
                available = set(board.pin_list())
                missing = sorted(
                    {pin for pin in tables.values() if pin not in available}
                )
                if missing:
                    raise ValueError(
                        f"The board has no pins named: {', '.join(missing)}. "
                        f"Available pins: {', '.join(sorted(available))}."
                    )

            # Lock down before any writes: lock_configuration() only freezes SET
            # statements, so a deferred read still lands its table afterwards.
            con = _duckdb.connect()
            _duckdb.lock_down(con)

            labels = list(tables)
            _check_labels_distinct(labels)
            _check_labels_free(con, labels)
            return _with_compiled_definitions(
                cls(
                    backend=DuckDBBackend(con),
                    tables=labels,
                    table_ids={label: TableId(table=label) for label in labels},
                    pending=_PendingPins(board=board, pins=dict(tables)),
                    dictionary=dictionary,
                )
            )

    def query(self, sql: str) -> list[dict[str, Any]]:
        """Run one read-only statement, rejecting anything else first.

        On a warehouse source the connection identity is checked before the
        statement is read: access to these tables was decided for one
        principal, role, and namespace, so a query raises rather than runs
        once any of those has moved.
        """
        from ._catalog import check_session

        check_session(self.backend, self.session)
        check_query(sql, dialect=self.backend.dialect())
        if self.pending is None:
            return self.backend.query(sql)
        return self._query_loading_pins(sql)

    def _query_compiled(
        self, sql: str, params: Mapping[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        """Run SQL commons compiled from quoted identifiers, literals, and binds.

        The read-only parse is skipped because it does not know every clause
        commons emits (Snowflake's `VARIABLES`). The statement must still be a
        single SELECT, and the session is still checked.
        """
        from ._catalog import check_session

        check_session(self.backend, self.session)
        if not is_single_select(sql, dialect=self.backend.dialect()):
            raise ValueError("Only a single read-only SELECT statement is allowed.")
        if params:
            return self.backend.query(sql, params)
        return self.backend.query(sql)

    def _query_trusted(self, sql: str) -> list[dict[str, Any]]:
        """Run a verified query a warehouse model declares, as written.

        The trusted-query check guards it instead of the read-only parse in
        `query`. That check runs the same parse, but when the parser cannot
        read the query (Snowflake's `SEMANTIC_VIEW` clause), it relies on its
        structural check rather than refusing. The session is still checked.
        """
        from ._catalog import check_session
        from ._semantic_models import check_trusted_query

        check_session(self.backend, self.session)
        check_trusted_query(sql)
        return self.backend.query(sql)

    def _query_loading_pins(self, sql: str) -> list[dict[str, Any]]:
        # Let DuckDB resolve the query's table references and drive loading off
        # the tables it reports missing: run it, load the pending tables the
        # error names, retry. A genuine error (bad column, syntax) surfaces
        # unchanged, and each pass either loads a table or stops, so the loop
        # is bounded. The lock spans the retry, so a table another thread
        # loads between the failure and the check cannot look genuinely absent.
        backend = self.backend
        assert isinstance(backend, DuckDBBackend)
        with backend.lock:
            while True:
                try:
                    return backend.query(sql)
                except Exception as error:
                    todo = self._pending_tables_named_in(str(error))
                    if not todo:
                        raise
                    self._load_pins(todo)

    def _pending_tables_named_in(self, message: str) -> list[str]:
        """Pending labels DuckDB reported as missing relations.

        Only the catalog error's own relation name is used. DuckDB echoes the
        failing statement in its message, so scanning the whole text would
        load a pin whose label merely appears in a string literal. Names are
        compared case-insensitively, because DuckDB identifiers are, and its
        error repeats whatever case the query used.
        """
        assert self.pending is not None
        head = _fold(message.lstrip())
        if not head.startswith(_fold(_MISSING_PREFIX)):
            return []
        matches = [
            label
            for label in self.pending.pins
            if head.startswith(_fold(f"{_MISSING_PREFIX}{label}{_MISSING_SUFFIX}"))
        ]
        if not matches:
            return []
        # One label can be a prefix of another up to the trailer, so `sales`
        # also matches the error for `sales does not exist archive`. DuckDB
        # names one relation, and the longest match is the one it named.
        return [max(matches, key=len)]

    def ensure_loaded(self) -> None:
        """Read every pin this source has not read yet.

        A board source loads a pin when a query names it, and that recovery
        lives on `query()`. A measure is handed the connection itself and
        never goes through `query()`, so nothing there would trigger the
        read and the measure would fail on a relation that does not exist
        yet. `source_ensure_all()` in `pkg-r/R/data-source.R` is the same
        step for the same reason. A source with nothing pending, which is
        every source that is not board-backed, does nothing.
        """
        if self.pending is None:
            return
        # A snapshot, because a loaded pin leaves `pins` as it goes.
        self.ensure_tables_loaded(list(self.pending.pins))

    def ensure_tables_loaded(self, tables: list[str]) -> None:
        """Read the pins behind `tables` that this source has not read yet.

        For a caller that reads a table's columns from the backend rather than
        through `query()`, which is where loading otherwise happens.
        `source_ensure_tables()` in `pkg-r/R/data-source.R` is the same step.
        """
        if self.pending is None:
            return
        todo = [table for table in tables if table in self.pending.pins]
        if todo:
            self._load_pins(todo)

    def _load_pins(self, labels: list[str]) -> None:
        assert self.pending is not None
        backend = self.backend
        assert isinstance(backend, DuckDBBackend)
        with (
            backend.lock,
            commons_span(
                "commons_data_source_read_board",
                {"commons.data_source.n_tables": len(labels)},
            ),
        ):
            for position, label in enumerate(labels):
                # Another thread may have loaded it while this one waited.
                pin = self.pending.pins.get(label)
                if pin is None:
                    continue
                value = self.pending.board.pin_read(pin)
                if not is_frame(value):
                    raise TypeError(
                        f"Pin {pin!r} is a {type(value).__name__}, not a data frame, "
                        f"so it cannot become the table {label!r}."
                    )
                staging = f"_commons_pin_{position}"
                backend.connection.register(staging, value)
                backend.connection.execute(
                    f"CREATE TABLE {_duckdb.quote_identifier(label)} AS "
                    f"SELECT * FROM {staging}"
                )
                backend.connection.unregister(staging)
                # Only after the write succeeds, so a failure is retried.
                del self.pending.pins[label]

    def dialect(self) -> str:
        """A hint for the system prompt, not a contract."""
        return self.backend.dialect()


def data_source(
    *args: Any,
    tables: Any = None,
    exclude: Any = None,
    dictionary: Any = None,
    **frames: Any,
) -> DataSource:
    """Create a data source from an engine, a pins board, or named frames.

    A thin dispatcher over the constructors, which are the documented way in.

    `tables`, `exclude`, and `dictionary` are keyword-only options, so all
    three names are reserved in every form: a frame passed under one of them
    is rejected with a TypeError naming it, never silently consumed.
    `tables` selects tables of the engine and board forms, `exclude` drops
    relations from a warehouse catalog listing by glob, and `dictionary`
    attaches a data dictionary to any form. To use one as a frame name, call
    `DataSource.from_frames()` directly.

    A dictionary's governed definitions are compiled for the source's
    dialect during construction, so construction raises if the dialect has
    no emitter (DuckDB, Snowflake, and Databricks have one), if a definition
    sits on a table the source does not expose, or if a metric mixes row and
    aggregate grain. On a warehouse the authored column spellings are bound
    to the names the catalog reported before anything is lowered, so it
    raises there only if a table declaring definitions matched no exposed
    relation, or if a definition names an authored column the selected
    relation does not have.

    A Snowflake selection also imports the warehouse's semantic views, and a
    Databricks selection its metric views. Their public metrics become
    trusted calculations, which their dimensions can group and filter. A
    view named in `tables` is read and checked for access when the source is
    created, and raises if it cannot be used. A view a namespace selection
    reaches is listed when the source is created and read only when the
    agent first inspects or uses it. Naming relations exactly also imports,
    where it can, the views in the same schemas that read only those
    relations; their access is checked only when the agent uses one. Name a
    view in `tables` to be sure it is imported.
    """
    from ._data_dictionary import as_data_dictionary

    if len(args) > 1:
        raise TypeError(
            f"data_source() accepts one positional argument, got {len(args)}."
        )

    resolved = as_data_dictionary(dictionary)
    if args:
        if frames:
            raise TypeError(
                "Pass either a connection or named data frames, not both. "
                f"Got a positional argument and the frames {sorted(frames)}."
            )
        source = _from_positional(args[0], tables, exclude, resolved)
    else:
        if tables is not None:
            raise TypeError(
                "`tables` selects tables of an engine or pins board; with "
                "named frames there is nothing for it to select."
            )
        if exclude is not None:
            raise TypeError(
                "`exclude` drops relations from a warehouse catalog listing; "
                "with named frames there is no listing to drop them from."
            )
        source = DataSource._from_frames(frames, resolved)
    return source


def _from_positional(
    value: Any, tables: Any, exclude: Any = None, dictionary: Any = None
) -> DataSource:
    if isinstance(value, sqlalchemy.Engine):
        return DataSource.from_engine(
            value, tables=tables, exclude=exclude, dictionary=dictionary
        )
    if hasattr(value, "pin_list") and hasattr(value, "pin_read"):
        if exclude is not None:
            raise TypeError(
                "`exclude` drops relations from a warehouse catalog listing; "
                "a pins board has no listing to drop them from."
            )
        return DataSource.from_board(value, tables, dictionary=dictionary)
    raise TypeError(
        "data_source() takes a SQLAlchemy Engine, a pins board, or named data "
        f"frames. Got {type(value).__name__}."
    )


def list_tables(source: DataSource) -> list[str]:
    """The table names an agent can query on `source`."""
    if not isinstance(source, DataSource):
        raise TypeError(f"Expected a DataSource, got {type(source).__name__}.")
    return list(source.tables)


def _check_named_frames(frames: dict[str, Any]) -> None:
    if not frames:
        raise TypeError(
            "data_source() needs at least one named data frame, a connection, "
            "or a pins board."
        )
    for name, frame in frames.items():
        if not is_frame(frame):
            raise TypeError(
                f"{name} must be a pandas or polars data frame, got "
                f"{type(frame).__name__}."
            )


def normalize_table_registry(tables: Any) -> dict[str, TableId]:
    """Turn a `tables` argument into label -> `TableId`.

    Strings containing dots are read as qualified names, at most three
    parts: catalog.schema.table. A literal table name containing a dot is
    spelled as a `TableId`.
    """
    if isinstance(tables, (str, TableId)):
        entries: list[Any] = [tables]
    elif isinstance(tables, (list, tuple)):
        entries = list(tables)
    else:
        raise TypeError(
            "tables must be a string, a TableId, or a list of them, got "
            f"{type(tables).__name__}."
        )

    registry: dict[str, TableId] = {}
    for entry in entries:
        table_id = _table_entry_id(entry)
        if table_id.label in registry:
            raise ValueError(
                f"tables must not contain duplicate labels: {table_id.label}."
            )
        registry[table_id.label] = table_id
    return registry


def _table_entry_id(entry: Any) -> TableId:
    if isinstance(entry, TableId):
        if not all(entry.parts):
            raise ValueError("TableId entries must not contain empty name components.")
        return entry
    if not isinstance(entry, str) or not entry:
        raise TypeError(
            f"Each entry in tables must be a table name or a TableId, got {entry!r}."
        )

    parts = entry.split(".")
    if any(part == "" for part in parts):
        raise ValueError(
            "Schema-qualified entries in tables must not contain empty name "
            f"components: {entry!r}."
        )
    if len(parts) > 3:
        raise ValueError(
            "A table name has at most three parts, catalog.schema.table, got "
            f"{entry!r}. Spell a name containing a dot as a TableId."
        )
    if len(parts) == 1:
        return TableId(table=entry)
    if len(parts) == 2:
        return TableId(table=parts[1], schema=parts[0])
    return TableId(table=parts[2], schema=parts[1], catalog=parts[0])


def _check_tables_exist(backend: Backend, registry: dict[str, TableId]) -> None:
    """Fail construction naming every table the connection does not have."""
    # One zero-row probe per table costs a round trip each, which dominates
    # startup against a remote warehouse, so probe them all in one statement
    # and only work out what is missing when that fails.
    probe = " UNION ALL ".join(
        f"SELECT 1 FROM {backend.quote(table_id)} WHERE 1 = 0"
        for table_id in registry.values()
    )
    try:
        backend.query(probe)
    except Exception as error:
        missing = _missing_tables(backend, registry)
        if not missing:
            # Permissions, connectivity, a dialect quirk in the probe: the
            # original error says more than a missing-table message could.
            raise
        available = ", ".join(sorted(backend.list_tables()))
        raise ValueError(
            f"tables names tables that are missing from the connection: "
            f"{', '.join(missing)}. Available tables: {available}."
        ) from error


def _missing_tables(backend: Backend, registry: dict[str, TableId]) -> list[str]:
    """Which requested tables the backend says it does not have.

    Absence is asked of the backend rather than inferred from a failed query,
    so a permissions or connectivity failure is not reported as a typo.
    """
    try:
        inspector = backend.inspector()
        if inspector is None:
            return []
        return [
            label for label, table_id in registry.items() if not inspector(table_id)
        ]
    except Exception:  # noqa: BLE001 - inconclusive; the caller re-raises
        return []


def _check_labels_distinct(labels: list[str]) -> None:
    """Reject labels that DuckDB would resolve to the same relation.

    DuckDB matches identifiers case-insensitively even when quoted, so
    `sales` and `SALES` are one table. Left unchecked, the second write
    fails with a raw DuckDB catalog error instead of naming the problem.
    """
    seen: dict[str, str] = {}
    for label in labels:
        first = seen.setdefault(_fold(label), label)
        if first != label:
            raise ValueError(
                f"Table names {first!r} and {label!r} differ only by case, and "
                "DuckDB treats them as one table. Choose distinct names."
            )


def _check_labels_free(con: Any, labels: list[str]) -> None:
    """Reject a table label that DuckDB already resolves.

    A board label such as `duckdb_tables` would resolve to DuckDB's own
    relation, so the pin would never load and the agent would silently query
    something else.
    """
    taken = [label for label in labels if _relation_resolves(con, label)]
    if taken:
        raise ValueError(
            f"These table names are already built-in DuckDB relations: "
            f"{', '.join(taken)}. Choose a different name for each."
        )


def _relation_resolves(con: Any, label: str) -> bool:
    try:
        con.execute(
            f"SELECT 1 FROM {_duckdb.quote_identifier(label)} WHERE 1 = 0"
        ).fetchall()
    except Exception:  # noqa: BLE001 - failing to resolve is the answer
        return False
    return True
