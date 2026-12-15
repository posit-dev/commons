"""The message protocol between the execution driver and its worker process.

Messages are newline-delimited JSON: one object per line, in both
directions.

The worker imports this module directly rather than as part of ``commons``.
It runs under ``python -I`` with only its own directory on the path, and
importing the package would pull the agent's dependencies into a process
that is deliberately kept free of them. For that reason, nothing in this
module may import from ``commons``.

Because the worker runs model-written code, the decode side treats every
incoming byte as untrusted. A line that does not match the protocol raises
``ProtocolError``; a channel that can no longer be trusted raises
``ChannelError``. Nothing named on the wire is imported or constructed
beyond the three supported frame libraries (pandas, polars, and pyarrow).

For reference, the following terminology is used throughout this module:
``driver`` and ``worker`` name the two processes; ``sender``
and ``receiver`` name the direction a message travels; ``reader`` and
``writer`` name the ``asyncio`` stream objects on either side of the
channel. The channel is the connected pair of pipes over which every message
travels between the two processes, one stream per direction.
"""

from __future__ import annotations

import asyncio
import base64
import importlib
import json
import numbers
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from typing import Any, Literal

__all__ = [
    "FRAME_BYTES_LIMIT",
    "OUTPUT_LIMIT",
    "PLOT_BYTES_LIMIT",
    "PLOT_EDGE_LIMIT",
    "PLOT_LIMIT",
    "STREAM_LIMIT",
    "Call",
    "ChannelError",
    "Error",
    "Message",
    "OpaqueValue",
    "Plot",
    "ProtocolError",
    "Ready",
    "Reply",
    "Request",
    "Result",
    "Segment",
    "Text",
    "decode_message",
    "decode_value",
    "encode_message",
    "encode_value",
    "png_size",
    "read_message",
    "write_message",
]

# Bounds on the channel's allowed traffic: how large, deep, or long a message,
# frame, value, or schema may be before the codec refuses or clips it.

# Longest message line. Pass as `limit=` when opening the channel (asyncio's
# default is 64 KiB); an over-limit message surfaces as `ChannelError`.
STREAM_LIMIT = 64 * 1024 * 1024

# Largest frame after Arrow decompression; compressed IPC means a small line
# can decode to far more. Bounds the memory a worker can make the driver allocate.
FRAME_BYTES_LIMIT = 1024**3

# Deepest a value may nest and still cross as JSON; deeper values cross as
# their repr, and an over-deep line is refused.
_JSON_DEPTH_LIMIT = 100

# Extra depth allowed for the envelope around the value itself.
_ENVELOPE_DEPTH = 8

# Frames cross as Arrow IPC; the sending library is always importable at the
# receiving end.
_FRAME_TYPES = {"pandas": "DataFrame", "polars": "DataFrame", "pyarrow": "Table"}

# Cap on the repr fallback, which must stay smaller than the value it replaces.
_REPR_TEXT_LIMIT = 10_000

# Printed output and tracebacks are clipped to this when a message would
# otherwise exceed STREAM_LIMIT.
_TEXT_CLIP_LIMIT = 1024 * 1024

# Largest frame that fits the line after base64 (4 bytes per 3), minus room
# for clipped text and the envelope. `encode_message` remains the final
# authority on the limit.
_FRAME_WIRE_LIMIT = (STREAM_LIMIT - 2 * _TEXT_CLIP_LIMIT - 4096) * 3 // 4

_TRUNCATION_NOTE = "\n[truncated by commons: the output exceeded the channel limit]"

# Most plots one reply may include; matplotlib's own warning about open
# figures starts at the same count.
PLOT_LIMIT = 20

# Most PNG bytes one reply's plots may total, before base64. That is a
# quarter of the line's length, or about a third once base64 adds its
# overhead, which leaves the rest for the value and the printed output.
PLOT_BYTES_LIMIT = STREAM_LIMIT // 4

# Longest edge either image of a plot may have. The worker's own images stay
# well inside it; the bound is for an image the worker did not make, which
# a provider or a browser would otherwise be asked to decode.
PLOT_EDGE_LIMIT = 4096

# Most segments one reply's output may have, plots included. The worker's
# capture starts a new text segment only when the stream changes or a plot
# comes between, and refuses new ones well before this.
OUTPUT_LIMIT = 10_000

_PLOT_DROP_NOTE = "[commons: the plots were dropped; they exceeded the channel limit]\n"

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

# Arrow IPC header types and the buffer-less field type, numbered per the
# format's flatbuffer schemas.
_SCHEMA = 1
_DICTIONARY_BATCH = 2
_RECORD_BATCH = 3
_NULL_TYPE = 1

# Deepest a schema may nest its fields; the walk below holds one iterator
# per level.
_SCHEMA_DEPTH_LIMIT = 128

# `_coerce_scalar` sentinel for a value with no JSON-carryable rendering.
_FALL_BACK = object()


class ProtocolError(Exception):
    """A line on the channel was not a valid protocol message.

    This error is recoverable: only the offending message is lost. See
    ``ChannelError`` for the unrecoverable case.
    """


class ChannelError(Exception):
    """The channel can no longer produce trustworthy message boundaries.

    Raised when a message overran the stream's limit: the reader has
    discarded bytes up to an offset the sender chose, so no later line can
    be trusted and the channel must be abandoned. This deliberately does not
    subclass ``ProtocolError``, so that callers which tolerate malformed
    lines cannot accidentally swallow it.
    """


@dataclass(frozen=True, kw_only=True)
class OpaqueValue:
    """A stand-in for a value that could not be copied across the channel.

    Values like an open file, a database connection, or a fitted model only
    make sense inside the process that holds them. For those, the channel
    carries the text a REPL would have shown.

    Both fields come from the sender, so treat them as untrusted text:
    escape them wherever they are rendered, and do not rely on
    ``type_name`` as proof of the value's type. The driver may send one
    back to the worker as a call handle, but its fields originated in an
    earlier worker result that ran model-written code.
    """

    type_name: str
    text: str


@dataclass(frozen=True, kw_only=True)
class Plot:
    """A figure the call drew, rendered once for the model and once for display.

    ``display_png`` has twice the pixels of ``png`` and is meant to be shown
    at ``png``'s size, so text stays sharp on high-density screens. Both
    images came from the worker; the decode side checks that each is a PNG
    and nothing more.
    """

    png: bytes
    display_png: bytes

    @property
    def width(self) -> int:
        """The model image's width in pixels, read from its header."""
        return int.from_bytes(self.png[16:20], "big")

    @property
    def height(self) -> int:
        """The model image's height in pixels, read from its header."""
        return int.from_bytes(self.png[20:24], "big")


@dataclass(frozen=True, kw_only=True)
class Text:
    """Text written to one stream, as a run of consecutive writes.

    Most of it is what the call printed. The worker's own notes, such as
    one saying a figure could not be drawn, are ``stderr`` text too.
    """

    stream: Literal["stdout", "stderr"]
    text: str


# One piece of a call's output. A reply's output lists them in the order they
# happened, so a plot appears between the text written before and after it.
Segment = Text | Plot


@dataclass(frozen=True, kw_only=True)
class Ready:
    """Sent by the worker to the driver once the sandbox is up and running."""


@dataclass(frozen=True, kw_only=True)
class Call:
    """Sent by the driver to the worker: code to run, and the handles it may use."""

    id: str
    code: str
    handles: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class Result:
    """Sent by the worker to the driver: what the code evaluated to, and what it output.

    ``value`` is ``None`` both when the code ended in a statement and when it
    ended in an expression that evaluated to ``None``. The two are equivalent
    to the model, which is why the REPL suppresses a ``None`` result.
    """

    id: str
    value: Any = None
    output: tuple[Segment, ...] = ()


@dataclass(frozen=True, kw_only=True)
class Error:
    """Sent by the worker to the driver: the code raised, and this is what it said.

    ``output`` is what the code wrote and drew before it raised. An
    interrupted call is reported with an empty ``output``.
    """

    id: str
    message: str
    traceback: str = ""
    output: tuple[Segment, ...] = ()


@dataclass(frozen=True, kw_only=True)
class Request:
    """Sent by the worker mid-call: asks the driver to run ``method`` on the host.

    The call that sent it waits for the matching ``Reply`` before it goes
    on. Both fields come from model-written code, so the driver treats them
    as untrusted input to the method it names.
    """

    id: str
    method: str
    arguments: Any = None


@dataclass(frozen=True, kw_only=True)
class Reply:
    """Sent by the driver to answer a ``Request``: a value, or an error message.

    An empty ``error`` means the request succeeded and ``value`` is its answer.
    """

    id: str
    value: Any = None
    error: str = ""


Message = Ready | Call | Result | Error | Request | Reply


def encode_value(value: Any) -> dict[str, Any]:
    """Render ``value`` as the JSON-shaped payload that carries it across the channel.

    DataFrames cross as Arrow IPC, and a ``Series`` crosses as a one-column
    frame. Everything else crosses as JSON when JSON can represent it —
    numpy scalars and arrays count, so ``df["a"].sum()`` arrives as a plain
    number — and as its ``repr`` when it cannot, which covers datetimes,
    ``Decimal``, and anything process-local. Containers arrive in their JSON
    shape: a tuple comes back as a list, dict keys come back as strings, and
    a container holding a frame crosses as its repr as a whole.

    This function never raises: a value that cannot cross, or that is too
    large for the channel, arrives as its repr. A bad value costs the value,
    never the call.
    """
    try:
        if isinstance(value, OpaqueValue):
            # The value has crossed once already: pass it through rather
            # than wrapping its repr in a second OpaqueValue.
            return {
                "encoding": "repr",
                "type": _clip(value.type_name),
                "text": _clip(value.text),
            }
        frame = _as_frame(value)
    except Exception:  # noqa: BLE001 - a spoofed __class__ must not escape
        # `isinstance` is model-controlled input (`__class__` is
        # assignable), so the classification itself has to sit inside the
        # fallback.
        return _repr_payload(value)
    if frame is not None:
        library, frame_value = frame
        data = _to_arrow_ipc(frame_value, library)
        # A column Arrow cannot hold (objects in a pandas `object` column,
        # complex numbers) or a frame too large for the channel falls back
        # to repr: one bad column costs the value, not the call.
        if data is not None and len(data) <= _FRAME_WIRE_LIMIT:
            return {
                "encoding": "arrow",
                "library": library,
                "data": base64.b64encode(data).decode("ascii"),
            }
        return _repr_payload(value)
    try:
        too_deep = _exceeds_json_depth(value)
    except Exception:  # noqa: BLE001 - a spoofed __class__ must not escape
        return _repr_payload(value)
    if too_deep:
        return _repr_payload(value)
    try:
        json.dumps(value)
    except Exception:  # noqa: BLE001 - any failure means the repr fallback
        coerced = _coerce_scalar(value)
        if coerced is not _FALL_BACK:
            return {"encoding": "json", "data": coerced}
        return _repr_payload(value)
    return {"encoding": "json", "data": value}


def _repr_payload(value: Any) -> dict[str, Any]:
    """A repr payload for ``value``.

    Uses ``repr``, never ``pickle``: a pickle stream is a program, and this
    one would have been written by whatever the worker just ran.
    """
    return {
        "encoding": "repr",
        "type": type(value).__name__,
        "text": _safe_repr(value),
    }


def _safe_repr(value: Any) -> str:
    """``repr(value)``, guaranteed to return bounded text and to never raise."""
    try:
        text = repr(value)
    except Exception:  # noqa: BLE001 - the last resort may not itself raise
        return f"<{type(value).__name__} whose repr raised>"
    if len(text) > _REPR_TEXT_LIMIT:
        return f"{text[:_REPR_TEXT_LIMIT]}… [{len(text):,} characters in full]"
    return text


def _exceeds_json_depth(value: Any, limit: int = _JSON_DEPTH_LIMIT) -> bool:
    """Whether ``value`` nests JSON containers deeper than ``limit``.

    The walk uses an explicit stack of iterators, one per level, so nesting
    depth alone cannot overflow the call stack. Auxiliary memory stays
    proportional to nesting depth, so a very wide hostile value pays one
    ``isinstance`` per element rather than a stack entry per child.
    """
    stack = [(_container_children(value), 1)]
    while stack:
        children, depth = stack[-1]
        # Only containers are ever yielded, so None is a safe sentinel.
        child = next(children, None)
        if child is None:
            stack.pop()
            continue
        if depth >= limit:
            return True
        stack.append((_container_children(child), depth + 1))
    return False


def _container_children(node: Any) -> Iterator[Any]:
    """The JSON-container children of ``node``, as a lazy iterator."""
    if isinstance(node, dict):
        children: Any = node.values()
    elif isinstance(node, (list, tuple)):
        children = node
    else:
        return iter(())
    return (child for child in children if isinstance(child, (dict, list, tuple)))


def _coerce_scalar(value: Any) -> Any:
    """A JSON-carryable rendering of a value JSON doesn't know, or ``_FALL_BACK``.

    numpy scalars are the common case: ``df["a"].sum()`` is an ``int64``,
    a JSON number in every respect but its class, and falling back to repr
    would silently downgrade it. numpy arrays cross as their ``tolist`` form.
    ``np.bool_``, datetimes, and ``Decimal`` deliberately stay as reprs:
    their reprs are readable, and guessing a type would change what the
    model sees.
    """
    if isinstance(value, numbers.Integral):
        candidate: Any = int(value)
    elif isinstance(value, numbers.Real):
        candidate = float(value)
    else:
        numpy = sys.modules.get("numpy")
        if numpy is None or not isinstance(value, numpy.ndarray):
            return _FALL_BACK
        try:
            candidate = value.tolist()
        except Exception:  # noqa: BLE001 - any failure means the repr fallback
            return _FALL_BACK
    try:
        # An object array's tolist can hide arbitrarily deep nesting; the
        # depth limit applies to what actually crosses, not to what was
        # asked for.
        if _exceeds_json_depth(candidate):
            return _FALL_BACK
        json.dumps(candidate)
    except Exception:  # noqa: BLE001 - any failure means the repr fallback
        # An int past the interpreter's digit limit, a complex array's
        # tolist: things JSON cannot carry after all.
        return _FALL_BACK
    return candidate


# Frames are recognized without importing anything: a value can only be a
# pandas frame if pandas is already imported, and forcing the import here
# would make the worker pay for a library the code it ran never asked for.
def _as_frame(value: Any) -> tuple[str, Any] | None:
    """The ``(library, frame)`` ``value`` can cross as, or ``None``.

    A ``Series`` crosses as a one-column frame, arriving as a ``DataFrame``
    with its name as the column name.
    """
    for library, name in _FRAME_TYPES.items():
        module = sys.modules.get(library)
        frame_type = getattr(module, name, None)
        if frame_type is not None and isinstance(value, frame_type):
            return library, value
    for library in ("pandas", "polars"):
        module = sys.modules.get(library)
        series_type = getattr(module, "Series", None)
        if series_type is not None and isinstance(value, series_type):
            return library, value.to_frame()
    return None


def _to_arrow_ipc(frame: Any, library: str) -> bytes | None:
    """``frame`` as Arrow IPC bytes, or ``None`` for a frame Arrow will not carry.

    Returning ``None`` rather than raising lets the caller fall back to
    repr. Arrow's refusals span exception types beyond ``ValueError`` and
    ``TypeError``, and a fake frame (``__class__`` is assignable) raises
    ``AttributeError``, so the catch covers all of ``Exception``.
    """
    try:
        pyarrow = importlib.import_module("pyarrow")
        if library == "pandas":
            table = pyarrow.Table.from_pandas(_deduplicated_columns(frame))
        elif library == "polars":
            table = frame.to_arrow()
        else:
            table = frame
        sink = pyarrow.BufferOutputStream()
        with pyarrow.ipc.new_stream(sink, table.schema) as writer:
            writer.write_table(table)
    except Exception:  # noqa: BLE001 - any refusal means the repr fallback
        return None
    return sink.getvalue().to_pybytes()


def _deduplicated_columns(frame: Any) -> Any:
    """Rename duplicated pandas columns the way pandas itself would.

    Arrow accepts duplicate field names; only ``Table.from_pandas`` refuses
    them, and the output of ``pd.concat(axis=1)`` is too common to lose over
    it. Names are compared as the text Arrow gives each field, and a renamed
    frame keeps that text, so labels such as ``NaN`` and ``"nan"`` that
    Arrow writes alike stay apart.
    """
    names = [_field_name(name) for name in frame.columns]
    if len(set(names)) == len(names) and not frame.columns.duplicated().any():
        return frame
    # A new name must also miss every name the frame already has, or
    # `a`, `a`, `a.1` would still hold two `a.1`.
    taken = set(names)
    seen: dict[str, int] = {}
    deduplicated = []
    for name in names:
        if name not in seen:
            seen[name] = 0
            deduplicated.append(name)
            continue
        count = seen[name]
        while f"{name}.{count + 1}" in taken:
            count += 1
        count += 1
        seen[name] = count
        taken.add(f"{name}.{count}")
        deduplicated.append(f"{name}.{count}")
    frame = frame.copy()
    frame.columns = deduplicated
    return frame


def _field_name(label: Any) -> str:
    """The field name Arrow gives a pandas column label, or its text."""
    try:
        from pyarrow.pandas_compat import _column_name_to_strings

        return str(_column_name_to_strings(label))
    except Exception:  # noqa: BLE001 - a label Arrow cannot name is renamed to its text
        return str(label)


# Annotated `Any` rather than `dict`, because the argument arrives off the
# channel: distrusting its shape is this function's job, not its caller's.
def decode_value(payload: Any, *, max_frame_bytes: int = FRAME_BYTES_LIMIT) -> Any:
    """Read back a payload written by ``encode_value``.

    Raises ``ProtocolError`` for anything that is not such a payload. The
    sender runs model-written code, so a malformed or hostile payload must
    surface as ``ProtocolError``, not as whatever a codec happens to raise
    first. A frame that would decode to more than ``max_frame_bytes`` is
    refused the same way, before that memory is allocated.
    """
    encoding = payload.get("encoding") if isinstance(payload, dict) else None
    try:
        if encoding == "json":
            return payload["data"]
        if encoding == "repr":
            type_name, text = payload["type"], payload["text"]
            if not isinstance(type_name, str) or not isinstance(text, str):
                raise TypeError("repr payload fields must be strings")
            return OpaqueValue(type_name=type_name, text=text)
        if encoding == "arrow":
            return _from_arrow_ipc(
                base64.b64decode(payload["data"]),
                payload.get("library", ""),
                max_frame_bytes,
            )
    except (KeyError, TypeError, ValueError, RecursionError) as error:
        raise ProtocolError(f"malformed value payload: {error}") from error
    raise ProtocolError(f"unknown value encoding: {encoding!r}")


def _from_arrow_ipc(data: bytes, library: str, max_frame_bytes: int) -> Any:
    """The frame in Arrow IPC ``data``, rebuilt with ``library``.

    Raises ``ProtocolError`` for an unknown library, a missing pyarrow, a
    stream that decodes past ``max_frame_bytes``, or anything pyarrow
    refuses.
    """
    # `library` names the module the frame is reconstructed with, so it is
    # checked against the known set before anything is imported: the wire
    # gets to choose among three names and nothing else.
    if library not in _FRAME_TYPES:
        raise ProtocolError(f"unknown frame library: {library!r}")
    try:
        pyarrow = importlib.import_module("pyarrow")
    except ImportError as error:
        raise ProtocolError(f"cannot decode a frame without pyarrow: {error}") from error
    # Only pandas spends a pointer on a null value. Arrow holds a null
    # column as a length and polars keeps it that way, so the cells the
    # caps below charge for are free unless the frame becomes a pandas
    # one; charging them anyway would refuse frames this module is willing
    # to encode.
    cells = library == "pandas"
    try:
        _check_ipc_size(data, max_frame_bytes, cells)
        reader = pyarrow.ipc.open_stream(pyarrow.py_buffer(data))
        table = _read_capped(reader, pyarrow, max_frame_bytes, cells)
        return _rebuild_frame(table, library)
    except (ImportError, RecursionError, *_arrow_refusals(pyarrow)) as error:
        raise ProtocolError(f"malformed value payload: {error}") from error


def _rebuild_frame(table: Any, library: str) -> Any:
    """``table`` rebuilt as the frame type ``library`` names.

    A table Arrow accepts can still be one pandas or polars will not hold;
    the size is already checked, so anything raised here is the payload's
    fault and surfaces as ``ProtocolError``.
    """
    try:
        if library == "pandas":
            return table.to_pandas()
        if library == "polars":
            return importlib.import_module("polars").from_arrow(table)
        return table
    except Exception as error:  # the boundary owes a ProtocolError, whatever raised
        raise ProtocolError(f"malformed value payload: {error}") from error


# --- the size cap, enforced before decompression ----------------------------


def _check_ipc_size(data: bytes, max_frame_bytes: int, cells: bool) -> None:
    """Refuse a stream that declares more than ``max_frame_bytes`` once decoded.

    Only the IPC framing and flatbuffer metadata are read: nothing is
    decompressed and no Arrow structure is built. Each record batch or
    dictionary delta is charged the sum of its buffers — the uncompressed
    length prefix for a compressed buffer, the declared length otherwise —
    plus one pointer per cell for the null fields named in the schema, which
    write no buffer of their own to be charged for. Anything that does not
    parse as the layout pyarrow's writer emits is refused; honest traffic
    never trips this, because every stream on this channel came from
    ``_to_arrow_ipc``.
    """
    pos = 0
    decoded = 0
    nulls = bytearray()
    while pos < len(data):
        marker = _u32(data, pos)
        pos += 4
        if marker == 0xFFFFFFFF:  # the continuation token
            metadata_length = _u32(data, pos)
            pos += 4
        else:  # streams from before IPC format 0.15 go straight to the length
            metadata_length = marker
        if metadata_length == 0:
            return
        if pos + metadata_length > len(data):
            raise ProtocolError("malformed value payload: truncated Arrow IPC metadata")
        metadata = data[pos : pos + metadata_length]
        pos += metadata_length
        body_length, kind, header = _ipc_message(metadata)
        if body_length < 0 or pos + body_length > len(data):
            raise ProtocolError("malformed value payload: truncated Arrow IPC body")
        body = data[pos : pos + body_length]
        pos += body_length
        if kind == _SCHEMA and header is not None:
            if cells:
                nulls = _null_fields(metadata, header)
        elif header is not None:
            # A dictionary batch carries one field's values, which the
            # schema's node positions do not describe and pandas does not
            # pay for; only a record batch is charged against them.
            decoded += _ipc_batch_size(
                metadata, header, body,
                nulls if kind == _RECORD_BATCH else bytearray(),
            )
            if decoded > max_frame_bytes:
                raise ProtocolError(
                    "a frame decodes to more than the channel allows "
                    f"({decoded:,} bytes declared, limit {max_frame_bytes:,})"
                )


def _ipc_message(metadata: bytes) -> tuple[int, int, int | None]:
    """The (body length, kind, header table offset) declared by one message."""
    root = _u32(metadata, 0)
    type_at = _table_field(metadata, root, 1)
    header_type = _u8(metadata, type_at) if type_at is not None else 0
    length_at = _table_field(metadata, root, 3)
    body_length = _i64(metadata, length_at) if length_at is not None else 0
    if header_type not in (_SCHEMA, _DICTIONARY_BATCH, _RECORD_BATCH):
        return body_length, header_type, None
    header_at = _table_field(metadata, root, 2)
    if header_at is None:
        raise ProtocolError("malformed value payload: IPC message with no header")
    header = header_at + _u32(metadata, header_at)
    if header_type == _DICTIONARY_BATCH:  # it wraps the RecordBatch it carries
        data_at = _table_field(metadata, header, 1)
        if data_at is None:
            raise ProtocolError("malformed value payload: dictionary batch with no data")
        header = data_at + _u32(metadata, data_at)
    return body_length, header_type, header


def _null_fields(metadata: bytes, schema: int) -> bytearray:
    """Which of the schema's field nodes have the null type, in batch order.

    Null fields write no buffer, so a batch's buffer sizes alone cannot
    reveal them; the schema must. They cost pandas a pointer per cell, so
    the size cap needs to know where they are.

    A batch lists its nodes in the same parent-before-child order this walk
    visits the fields, so a field's position here is what the batch is
    charged by. A dictionary-encoded field is a single node; its values
    arrive in their own batch and cost pandas nothing.
    """
    fields_at = _table_field(metadata, schema, 1)
    if fields_at is None:
        return bytearray()
    # A flag per field costs one byte each; positions of the null fields
    # would cost an object each in a schema naming millions of fields.
    flags = bytearray()
    # A hand-built schema can point a field's children back at the field
    # itself, cycling forever. No field costs fewer than sixteen bytes of
    # message, so the message length bounds the walk.
    budget = len(metadata) // 16
    # Keep one iterator per level rather than a list of every field: the
    # sender chooses the counts, and a declared vector can be too long to
    # read in.
    stack = [_tables(metadata, fields_at)]
    while stack:
        field = next(stack[-1], None)
        if field is None:
            stack.pop()
            continue
        if budget <= 0:
            raise ProtocolError(
                "malformed value payload: IPC schema overruns its message"
            )
        budget -= 1
        encoded = _table_field(metadata, field, 4) is not None
        type_at = _table_field(metadata, field, 2)
        is_null = type_at is not None and _u8(metadata, type_at) == _NULL_TYPE
        flags.append(1 if is_null and not encoded else 0)
        children_at = _table_field(metadata, field, 5)
        if encoded or children_at is None:
            continue
        if len(stack) >= _SCHEMA_DEPTH_LIMIT:
            raise ProtocolError("malformed value payload: IPC schema nests too deep")
        stack.append(_tables(metadata, children_at))
    # Most frames have no null field at all and owe the batches nothing.
    return flags if 1 in flags else bytearray()


def _tables(buf: bytes, loc: int) -> Iterator[int]:
    """Where each table in the vector of tables at ``loc`` begins."""
    start, count = _vector(buf, loc)
    # Each entry is a 4-byte offset and must fit inside the message.
    if count > (len(buf) - start) // 4:
        raise ProtocolError(
            "malformed value payload: IPC field count overruns its message"
        )
    return (start + 4 * i + _u32(buf, start + 4 * i) for i in range(count))


def _ipc_batch_size(
    metadata: bytes, batch: int, body: bytes, nulls: bytearray
) -> int:
    """The decoded size one record batch declares, in bytes."""
    buffers_at = _table_field(metadata, batch, 2)
    compressed = _table_field(metadata, batch, 3) is not None
    size = _null_node_size(metadata, batch, nulls)
    if buffers_at is not None:
        start, count = _vector(metadata, buffers_at)
        # A count that lies would churn allocations until the reads ran out
        # of message; each entry is 16 bytes and must fit inside it.
        if count > (len(metadata) - start) // 16:
            raise ProtocolError(
                "malformed value payload: IPC buffer count overruns its message"
            )
        for i in range(count):
            offset = _i64(metadata, start + 16 * i)
            length = _i64(metadata, start + 16 * i + 8)
            if offset < 0 or length < 0 or offset + length > len(body):
                raise ProtocolError("malformed value payload: IPC buffer outside its body")
            if length == 0:
                continue
            if not compressed:
                size += length
                continue
            if length < 8:
                # The prefix below is those eight bytes; a shorter buffer
                # would charge the batch a negative number of them.
                raise ProtocolError(
                    "malformed value payload: IPC buffer shorter than its prefix"
                )
            prefix = _i64(body, offset)
            if prefix < -1:
                raise ProtocolError("malformed value payload: bad IPC buffer prefix")
            # A compressed buffer starts with its uncompressed length; -1
            # marks a buffer stored uncompressed, which is what cost it the
            # prefix.
            size += length - 8 if prefix == -1 else prefix
    return size


def _null_node_size(metadata: bytes, batch: int, nulls: bytearray) -> int:
    """What the batch's null fields cost, at one pointer per cell.

    Each null field is charged by its own node's length rather than the
    batch's, so a nested one is charged for the values it holds: a single
    row of ``list<null>`` costs one offsets buffer on the wire, and its
    child node says how many nulls that row unpacks into.
    """
    if not nulls:
        return 0
    nodes_at = _table_field(metadata, batch, 1)
    if nodes_at is None:
        raise ProtocolError("malformed value payload: IPC batch with no field nodes")
    start, count = _vector(metadata, nodes_at)
    # The entries are 16 bytes each and must fit inside the message.
    if count > (len(metadata) - start) // 16:
        raise ProtocolError(
            "malformed value payload: IPC node count overruns its message"
        )
    if count < len(nulls):
        raise ProtocolError("malformed value payload: IPC batch short of its schema")
    size = 0
    for at, is_null in enumerate(nulls):
        if not is_null:
            continue
        length = _i64(metadata, start + 16 * at)
        if length < 0:
            # The length is signed on the wire and charged against the
            # limit below; a negative one would pay the batch back for its
            # buffers.
            raise ProtocolError("malformed value payload: IPC node of negative length")
        size += 8 * length
    return size


def _table_field(buf: bytes, table: int, index: int) -> int | None:
    """Where field ``index`` lives in the flatbuffer table, or None if absent."""
    vtable = table - _read_int(buf, table, 4, signed=True)
    entry = 4 + 2 * index
    if entry + 2 > _u16(buf, vtable):
        return None
    offset = _u16(buf, vtable + entry)
    return table + offset if offset else None


def _vector(buf: bytes, loc: int) -> tuple[int, int]:
    """(first element, count) of the flatbuffer vector whose offset is at ``loc``."""
    start = loc + _u32(buf, loc)
    return start + 4, _u32(buf, start)


def _read_int(buf: bytes, off: int, size: int, signed: bool = False) -> int:
    """The little-endian integer of ``size`` bytes at ``off``, refusing a short buffer."""
    if off < 0 or off + size > len(buf):
        raise ProtocolError("malformed value payload: truncated Arrow IPC metadata")
    return int.from_bytes(buf[off : off + size], "little", signed=signed)


def _u8(buf: bytes, off: int) -> int:
    """The unsigned 8-bit integer at ``off``."""
    return _read_int(buf, off, 1)


def _u16(buf: bytes, off: int) -> int:
    """The unsigned 16-bit integer at ``off``."""
    return _read_int(buf, off, 2)


def _u32(buf: bytes, off: int) -> int:
    """The unsigned 32-bit integer at ``off``."""
    return _read_int(buf, off, 4)


def _i64(buf: bytes, off: int) -> int:
    """The signed 64-bit integer at ``off``."""
    return _read_int(buf, off, 8, signed=True)


def _read_capped(reader: Any, pyarrow: Any, max_frame_bytes: int, cells: bool) -> Any:
    """Read the stream, refusing to decode past ``max_frame_bytes``.

    This is the runtime backstop to ``_check_ipc_size``, which enforces the
    cap from the stream's declared metadata before anything decompresses.
    The two should agree; if a crafted stream ever divides them, counting
    batches as they materialize bounds the damage to one batch past the cap.
    """
    batches = []
    decoded = 0
    for batch in reader:
        decoded += _batch_cost(batch, pyarrow, cells)
        if decoded > max_frame_bytes:
            raise ProtocolError(
                "a frame decodes to more than the channel allows "
                f"({decoded:,} bytes read, limit {max_frame_bytes:,})"
            )
        batches.append(batch)
    return pyarrow.Table.from_batches(batches, schema=reader.schema)


def _batch_cost(batch: Any, pyarrow: Any, cells: bool) -> int:
    """What one batch costs once it becomes a frame, in bytes.

    ``nbytes`` is what Arrow holds, which is nothing for a null value: a
    wide frame of null columns, or one row of a list of them, is kilobytes
    of Arrow but a pointer per cell of pandas. Charging those cells keeps
    this in step with the pre-flight check instead of sharing its blind
    spot — and only where they actually cost anything.
    """
    if not cells:
        return batch.nbytes
    nulls = sum(_null_cells(column, pyarrow) for column in batch.columns)
    return batch.nbytes + 8 * nulls


def _null_cells(array: Any, pyarrow: Any) -> int:
    """How many values in ``array`` have the null type.

    Dictionary arrays are not walked into, for the reason ``_null_fields``
    gives: their values reach pandas by index, never one pointer each.
    """
    kind = array.type
    if pyarrow.types.is_null(kind):
        return len(array)
    if pyarrow.types.is_struct(kind) or pyarrow.types.is_union(kind):
        children: Any = (array.field(i) for i in range(kind.num_fields))
    elif hasattr(array, "values"):  # every flavour of list, and map
        children = (array.values,)
    else:
        return 0
    return sum(_null_cells(child, pyarrow) for child in children)


def _arrow_refusals(pyarrow: Any) -> tuple[type[BaseException], ...]:
    """The exception types pyarrow raises for a stream it refuses.

    ``ArrowInvalid`` and ``ArrowTypeError`` are ``ValueError`` and
    ``TypeError``, but ``ArrowNotImplementedError`` and others are not, so
    the builtin types alone would let a real refusal through.
    ``ArrowIOError`` is named separately because it does not descend from
    ``ArrowException``.
    """
    return (TypeError, ValueError, pyarrow.ArrowException, pyarrow.ArrowIOError)


def encode_message(message: Message) -> bytes:
    """Render ``message`` as the single line that contains it.

    When the plots total more than ``PLOT_BYTES_LIMIT``, all of them are
    dropped, with a note, before anything is encoded. A message that would still exceed ``STREAM_LIMIT`` is
    shrunk: text is clipped, then plots are dropped with a note, then
    values are replaced by their reprs. Raises ``ProtocolError`` when
    nothing is left to shrink (a ``Call`` with megabytes of code, say),
    because a line no reader can consume would block the channel.
    """
    if _plot_bytes(message) > PLOT_BYTES_LIMIT:
        # Dropped before encoding, so oversized plots are never copied into
        # base64 only to be thrown away.
        message = _drop_plots(message)
    line = _encode_line(message)
    if len(line) <= STREAM_LIMIT:
        return line
    message = _shrink_text(message)
    line = _encode_line(message)
    if len(line) <= STREAM_LIMIT:
        return line
    message = _drop_plots(message)
    line = _encode_line(message)
    if len(line) <= STREAM_LIMIT:
        return line
    line = _encode_line(_shrink_values(message))
    if len(line) > STREAM_LIMIT:
        raise ProtocolError(
            f"a {type(message).__name__} message is {len(line):,} bytes, "
            f"longer than the channel allows ({STREAM_LIMIT:,})"
        )
    return line


def _encode_line(message: Message) -> bytes:
    """``message`` as one newline-terminated line of ASCII-safe JSON."""
    # `ensure_ascii` is what keeps the line a single line: it escapes every
    # newline inside a string, so only the terminator below is a real one.
    return json.dumps(_message_body(message), ensure_ascii=True).encode() + b"\n"


def _message_body(message: Message) -> dict[str, Any]:
    """The JSON object for ``message``, with any carried values encoded."""
    match message:
        case Ready():
            return {"type": "ready"}
        case Call():
            return {
                "type": "call",
                "id": message.id,
                "code": message.code,
                "handles": {
                    name: encode_value(value)
                    for name, value in message.handles.items()
                },
            }
        case Result():
            return {
                "type": "result",
                "id": message.id,
                "value": encode_value(message.value),
                "output": [_segment_body(segment) for segment in message.output],
            }
        case Error():
            return {
                "type": "error",
                "id": message.id,
                "message": message.message,
                "traceback": message.traceback,
                "output": [_segment_body(segment) for segment in message.output],
            }
        case Request():
            return {
                "type": "request",
                "id": message.id,
                "method": message.method,
                "arguments": encode_value(message.arguments),
            }
        case Reply():
            value = encode_value(message.value)
            if value.get("encoding") == "repr":
                # The call would take the text for the answer itself.
                raise ProtocolError(
                    "the answer is too large to send whole, or is not a value "
                    "the session can receive"
                )
            return {
                "type": "reply",
                "id": message.id,
                "value": value,
                "error": message.error,
            }
        case _:
            raise ProtocolError(
                f"not a message this protocol defines: {type(message).__name__}"
            )


def _segment_body(segment: Segment) -> dict[str, str]:
    """The JSON object for one output segment, with a plot's images in base64."""
    match segment:
        case Text():
            return {"type": "text", "stream": segment.stream, "text": segment.text}
        case Plot():
            return {
                "type": "plot",
                "png": base64.b64encode(segment.png).decode("ascii"),
                "display_png": base64.b64encode(segment.display_png).decode("ascii"),
            }
        case _:
            raise ProtocolError(
                f"not an output segment: {type(segment).__name__}"
            )


def _shrink_text(message: Message) -> Message:
    """The same message with its output, error message, and traceback clipped."""
    match message:
        case Result():
            return replace(message, output=_clip_output(message.output))
        case Error():
            return replace(
                message,
                message=_clip(message.message),
                traceback=_clip(message.traceback),
                output=_clip_output(message.output),
            )
        case Reply():
            return replace(message, error=_clip(message.error))
        case _:
            return message


def _clip_output(output: tuple[Segment, ...]) -> tuple[Segment, ...]:
    """``output`` with each stream's text clipped to ``_TEXT_CLIP_LIMIT`` in total.

    The stream's text is cut where it exceeds the limit, and its later
    segments are dropped. Plots and the note that plots were dropped are
    kept where they are.
    """
    used = {"stdout": 0, "stderr": 0}
    clipped: set[str] = set()
    kept: list[Segment] = []
    for segment in output:
        if not isinstance(segment, Text) or segment.text == _PLOT_DROP_NOTE:
            kept.append(segment)
            continue
        if segment.stream in clipped:
            continue
        room = _TEXT_CLIP_LIMIT - used[segment.stream]
        if len(segment.text) <= room:
            used[segment.stream] += len(segment.text)
            kept.append(segment)
            continue
        kept.append(replace(segment, text=segment.text[:room] + _TRUNCATION_NOTE))
        clipped.add(segment.stream)
    return tuple(kept)


def _plots_of(message: Message) -> list[Plot]:
    """The plots in ``message``'s output, in order."""
    match message:
        case Result() | Error():
            return [segment for segment in message.output if isinstance(segment, Plot)]
        case _:
            return []


def _plot_bytes(message: Message) -> int:
    """The PNG bytes ``message``'s plots total, before base64."""
    return sum(len(p.png) + len(p.display_png) for p in _plots_of(message))


def _drop_plots(message: Message) -> Message:
    """The same message without its plots, saying so at the end of its output."""
    match message:
        case Result() | Error() if _plots_of(message):
            output = tuple(s for s in message.output if not isinstance(s, Plot))
            note = Text(stream="stderr", text=_PLOT_DROP_NOTE)
            return replace(message, output=(*output, note))
        case _:
            return message


def _shrink_values(message: Message) -> Message:
    """The same message with its values replaced by their reprs.

    The code in a ``Call`` is never touched: a truncated program is worse
    than an unsent one.
    """
    match message:
        case Result() | Reply():
            return replace(message, value=_as_opaque(message.value))
        case Request():
            return replace(message, arguments=_as_opaque(message.arguments))
        case Call():
            return replace(
                message,
                handles={
                    name: _as_opaque(value)
                    for name, value in message.handles.items()
                },
            )
        case _:
            return message


def _as_opaque(value: Any) -> Any:
    """``value`` as an ``OpaqueValue``, passing one through unchanged."""
    if isinstance(value, OpaqueValue):
        return value
    return OpaqueValue(type_name=type(value).__name__, text=_safe_repr(value))


def _clip(text: str) -> str:
    """``text`` clipped to ``_TEXT_CLIP_LIMIT``, with a truncation note appended."""
    if len(text) <= _TEXT_CLIP_LIMIT:
        return text
    return text[:_TEXT_CLIP_LIMIT] + _TRUNCATION_NOTE


def decode_message(line: bytes | str, *, max_frame_bytes: int = FRAME_BYTES_LIMIT) -> Message:
    """Read back a line written by ``encode_message``.

    Raises ``ProtocolError`` for anything else: not JSON, not an object, an
    unknown message type, or fields that are missing, extra, or the wrong
    shape. Every field came off the channel, so nothing about its shape is
    guaranteed; a wrong shape must fail here rather than much later, in a
    driver that keys its in-flight calls on ``id``.

    ``line`` is assumed to be bounded already by the reader that produced
    it: ``read_message`` refuses anything past ``STREAM_LIMIT`` before a
    line gets here. Its length is not checked again, so a caller reading
    from somewhere else must enforce that bound itself.
    """
    try:
        body = json.loads(line)
    except (ValueError, RecursionError) as error:  # bad JSON, bad UTF-8
        raise ProtocolError(f"not a protocol message: {_abbrev(line)}") from error
    if not isinstance(body, dict) or _exceeds_json_depth(
        body, _JSON_DEPTH_LIMIT + _ENVELOPE_DEPTH
    ):
        raise ProtocolError(f"not a protocol message: {_abbrev(line)}")
    kind = body.get("type")
    match kind:
        case "ready":
            _refuse_unknown_fields(body, "ready", {"type"})
            return Ready()
        case "call":
            _refuse_unknown_fields(body, "call", {"type", "id", "code", "handles"})
            return Call(
                id=_required_text(body, "id", "call"),
                code=_required_text(body, "code", "call"),
                handles=_decode_handles(body, max_frame_bytes),
            )
        case "result":
            _refuse_unknown_fields(body, "result", {"type", "id", "value", "output"})
            return Result(
                id=_required_text(body, "id", "result"),
                value=_decode_result_value(body, max_frame_bytes),
                output=_decode_output(body, "result"),
            )
        case "error":
            _refuse_unknown_fields(
                body, "error", {"type", "id", "message", "traceback", "output"}
            )
            return Error(
                id=_required_text(body, "id", "error"),
                message=_required_text(body, "message", "error"),
                traceback=_optional_text(body, "traceback", "error"),
                output=_decode_output(body, "error"),
            )
        case "request":
            _refuse_unknown_fields(
                body, "request", {"type", "id", "method", "arguments"}
            )
            return Request(
                id=_required_text(body, "id", "request"),
                method=_required_text(body, "method", "request"),
                arguments=decode_value(
                    body.get("arguments"), max_frame_bytes=max_frame_bytes
                )
                if "arguments" in body
                else None,
            )
        case "reply":
            _refuse_unknown_fields(body, "reply", {"type", "id", "value", "error"})
            return Reply(
                id=_required_text(body, "id", "reply"),
                value=_decode_result_value(body, max_frame_bytes),
                error=_optional_text(body, "error", "reply"),
            )
        case _:
            raise ProtocolError(f"unknown message type: {kind!r}")


def _refuse_unknown_fields(body: dict[str, Any], kind: str, known: set[str]) -> None:
    """Raise ``ProtocolError`` if ``body`` carries fields outside ``known``."""
    unknown = sorted(set(body) - known)
    if unknown:
        raise ProtocolError(f"malformed {kind} message: unknown field {unknown[0]!r}")


def _required_text(body: dict[str, Any], name: str, kind: str) -> str:
    """The string field ``name`` from ``body``, refusing a missing or non-string one."""
    if name not in body:
        raise ProtocolError(f"malformed {kind} message: missing {name}")
    value = body[name]
    if not isinstance(value, str):
        raise ProtocolError(f"malformed {kind} message: {name} must be a string")
    return value


def _optional_text(body: dict[str, Any], name: str, kind: str) -> str:
    """The string field ``name`` from ``body``, or ``""`` when absent."""
    if name not in body:
        return ""
    value = body[name]
    if not isinstance(value, str):
        raise ProtocolError(f"malformed {kind} message: {name} must be a string")
    return value


def _decode_handles(body: dict[str, Any], max_frame_bytes: int) -> dict[str, Any]:
    """The ``handles`` mapping of a call body, each value decoded."""
    if "handles" not in body:
        return {}
    raw = body["handles"]
    if not isinstance(raw, dict):
        raise ProtocolError("malformed call message: handles must be a mapping")
    return {
        key: decode_value(item, max_frame_bytes=max_frame_bytes)
        for key, item in raw.items()
    }


def png_size(data: bytes) -> tuple[int, int]:
    """The ``(width, height)`` a PNG's header declares, refusing anything else.

    Raises ``ValueError`` unless ``data`` starts with the PNG signature and a
    well-formed IHDR chunk whose edges are between 1 and ``PLOT_EDGE_LIMIT``.
    The pixel data is not decoded; the bound on the declared size is what
    keeps a later decode from allocating more memory than a plot should need.
    """
    if (
        len(data) < 33
        or not data.startswith(_PNG_SIGNATURE)
        or data[8:16] != b"\x00\x00\x00\x0dIHDR"
    ):
        raise ValueError("not a PNG image")
    width = int.from_bytes(data[16:20], "big")
    height = int.from_bytes(data[20:24], "big")
    if not (1 <= width <= PLOT_EDGE_LIMIT and 1 <= height <= PLOT_EDGE_LIMIT):
        raise ValueError(
            f"a {width}x{height} image is outside 1..{PLOT_EDGE_LIMIT} pixels a side"
        )
    return width, height


def _decode_output(body: dict[str, Any], kind: str) -> tuple[Segment, ...]:
    """The ``output`` of a result or error body, each segment checked.

    The worker enforces these same bounds on segments, plots, and plot
    bytes. They are enforced again here because the worker runs model code
    and cannot be relied on to enforce them.
    """
    raw = body.get("output", [])
    if not isinstance(raw, list) or len(raw) > OUTPUT_LIMIT:
        raise ProtocolError(
            f"malformed {kind} message: output must be a list of at most "
            f"{OUTPUT_LIMIT} segments"
        )
    output = tuple(_decode_segment(item) for item in raw)
    plots = [segment for segment in output if isinstance(segment, Plot)]
    if len(plots) > PLOT_LIMIT:
        raise ProtocolError(
            f"malformed {kind} message: more than {PLOT_LIMIT} plots"
        )
    if sum(len(p.png) + len(p.display_png) for p in plots) > PLOT_BYTES_LIMIT:
        raise ProtocolError(
            f"malformed {kind} message: plots exceed {PLOT_BYTES_LIMIT:,} bytes"
        )
    return output


def _decode_segment(item: Any) -> Segment:
    """One segment of a reply's output: a run of text, or a plot."""
    kind = item.get("type") if isinstance(item, dict) else None
    if kind == "text":
        if set(item) != {"type", "stream", "text"}:
            raise ProtocolError("malformed text segment: expected stream and text")
        stream, text = item["stream"], item["text"]
        if stream not in ("stdout", "stderr") or not isinstance(text, str):
            raise ProtocolError("malformed text segment: bad stream or text")
        return Text(stream=stream, text=text)
    if kind == "plot":
        return _decode_plot(item)
    raise ProtocolError(f"malformed output segment: unknown type {kind!r}")


def _decode_plot(item: dict[str, Any]) -> Plot:
    """One plot segment, refusing anything but two base64 PNGs."""
    if set(item) != {"type", "png", "display_png"}:
        raise ProtocolError("malformed plot: expected exactly png and display_png")
    images = []
    for name in ("png", "display_png"):
        text = item[name]
        if not isinstance(text, str):
            raise ProtocolError(f"malformed plot: {name} must be a string")
        try:
            data = base64.b64decode(text, validate=True)
        except ValueError as error:
            raise ProtocolError(f"malformed plot: {name} is not base64") from error
        try:
            png_size(data)
        except ValueError as error:
            raise ProtocolError(f"malformed plot: {name}: {error}") from error
        images.append(data)
    return Plot(png=images[0], display_png=images[1])


def _decode_result_value(body: dict[str, Any], max_frame_bytes: int) -> Any:
    """The decoded ``value`` of a result body, or ``None`` when absent."""
    if "value" not in body:
        return None
    return decode_value(body["value"], max_frame_bytes=max_frame_bytes)


def _abbrev(line: bytes | str, limit: int = 200) -> str:
    """A short rendering of a rejected line, for an error message.

    The whole line can be megabytes of sender-chosen bytes; it does not
    belong whole in a log or in a model's context.
    """
    text = repr(line)
    return text if len(text) <= limit else text[:limit] + "…"


async def read_message(
    reader: asyncio.StreamReader, *, max_frame_bytes: int = FRAME_BYTES_LIMIT
) -> Message | None:
    """Read the next message, or ``None`` once the channel is done.

    An exited worker ends the channel without error, so that is an answer
    rather than an exception. A line past the stream's limit is a
    ``ChannelError``, on that call and on every later one: the reader has
    discarded bytes up to an offset the sender chose, so no later boundary
    can be trusted and the channel must be abandoned.
    """
    latched = getattr(reader, "_commons_channel_error", None)
    if latched is not None:
        raise latched
    try:
        line = await reader.readline()
    except ValueError as error:
        channel_error = ChannelError(
            "a message was longer than the channel allows; the channel "
            "cannot be resynchronised and must be abandoned"
        )
        # Latch onto the reader so a caller that catches and continues
        # cannot get a "recovered" read positioned by the sender.
        # (`setattr` because the latch is ours, not part of StreamReader's
        # typed surface.)
        setattr(reader, "_commons_channel_error", channel_error)  # noqa: B010
        raise channel_error from error
    if not line:
        return None
    return decode_message(line, max_frame_bytes=max_frame_bytes)


async def write_message(writer: asyncio.StreamWriter, message: Message) -> None:
    """Send ``message``, waiting for the receiver to keep up.

    Raises ``ProtocolError`` if the message cannot be made to fit the
    channel, and ``OSError`` — usually ``ConnectionResetError`` — once the
    receiver is gone.
    """
    writer.write(encode_message(message))
    await writer.drain()
