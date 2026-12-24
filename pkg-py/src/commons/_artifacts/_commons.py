"""The `commons` object that a document's code calls to get data.

A document's cells can call `commons.metrics(...)`, `commons.run_sql(...)`,
and two other methods. The `commons` they see is a stand-in for the app's
`Commons` object, because the document's session has no data connection:

1. `KNIT_INIT` defines the stand-in in the document's session.
2. Each of its methods sends the method name and arguments to the app.
3. In the app, `resolve_artifact_input` checks the call, runs it on the real
   `Commons` object, and returns a table or a plain value.

The model writes the document's code, so the app checks every call itself and
trusts nothing the session sends.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import numbers
import sys
import threading
import weakref
from collections.abc import Callable
from typing import Any

from .._execution._protocol import STREAM_LIMIT, _deduplicated_columns, encode_value
from .._measure_results import _is_instance
from .._tools import _parse_json_arguments
from ._html import _is_table

__all__ = [
    "ARTIFACT_COMMONS_METHODS",
    "KNIT_INIT",
    "Resolve",
    "ask_host",
    "resolve_artifact_input",
]

Resolve = Callable[[str, Any], Any]

# The `commons` methods a document may call, which are the trusted
# calculations and SQL.
ARTIFACT_COMMONS_METHODS = ("measure", "metrics", "calculation", "run_sql")

# Defines the stand-in `commons`. Run in each new session, before its first cell.
KNIT_INIT = '''
def _commons_call(method, arguments):
    try:
        import pandas
        import pyarrow

        # Converting a period registers pandas' period and interval types,
        # which Arrow must know before it reads the answer.
        pyarrow.array(pandas.array([], dtype="period[D]"))
    except ImportError:
        return _host_request(method, arguments)
    value = _host_request(method, arguments)
    # A table arrives as Arrow or polars; documents work with pandas where it
    # exists.
    return _as_pandas(value, pandas) if hasattr(value, "to_pandas") else value


def _as_pandas(value, pandas):
    """``value`` as a pandas frame, with every integer column and index exact.

    Integers become pandas' nullable types, since a plain integer column
    with a null becomes floats, which round large values.
    """
    import pyarrow

    table = value if isinstance(value, pyarrow.Table) else value.to_arrow()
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
    for type_ in table.schema.types:
        # Arrow restores a period or interval index only when told its type.
        if isinstance(type_, pyarrow.ExtensionType):
            nullable[type_] = type_.to_pandas_dtype()
    names = table.column_names
    if len(set(names)) == len(names):
        return table.to_pandas(types_mapper=nullable.get)
    # Arrow matches types to fields by name, so fields that share one are
    # converted by position. An index then stays a column.
    frame = table.rename_columns([str(i) for i in range(len(names))]).to_pandas(
        types_mapper=nullable.get, ignore_metadata=True
    )
    frame.columns = names
    return frame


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
    if "arguments" in arguments:
        # The matching tools take these as JSON text, so a document may too.
        parsed = _parse_json_arguments(arguments["arguments"])
        arguments = {**arguments, "arguments": parsed}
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
