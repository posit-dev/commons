"""The wire between the execution driver and its worker."""

from __future__ import annotations

import asyncio
import base64
import decimal
import json
import math
import os
import random
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from commons._execution import _protocol
from commons._execution._env import worker_command, worker_env
from commons._execution._protocol import (
    OUTPUT_LIMIT,
    PLOT_BYTES_LIMIT,
    PLOT_EDGE_LIMIT,
    PLOT_LIMIT,
    STREAM_LIMIT,
    Call,
    ChannelError,
    Error,
    OpaqueValue,
    Plot,
    ProtocolError,
    Ready,
    Reply,
    Request,
    Result,
    Text,
    decode_message,
    decode_value,
    encode_message,
    encode_value,
    read_message,
    write_message,
)


def round_trip(message):
    return decode_message(encode_message(message))


def out(text: str) -> Text:
    return Text(stream="stdout", text=text)


def err(text: str) -> Text:
    return Text(stream="stderr", text=text)


def printed(message, stream: str = "stdout") -> str:
    """Everything ``message``'s output wrote to ``stream``."""
    return "".join(
        s.text for s in message.output if isinstance(s, Text) and s.stream == stream
    )


def plots(message) -> list:
    return [s for s in message.output if isinstance(s, Plot)]


def test_a_call_carries_its_code_and_id():
    call = Call(id="c1", code="x = 1")
    assert round_trip(call) == call


def test_a_message_occupies_exactly_one_line():
    # The framing is the line, so code that itself contains newlines has to
    # survive as one: a stray newline would be read as a second message.
    encoded = encode_message(Call(id="c1", code="x = 1\ny = 2\n"))
    assert encoded.endswith(b"\n")
    assert b"\n" not in encoded[:-1]


def test_a_ready_announcement_round_trips():
    assert round_trip(Ready()) == Ready()


def test_a_result_carries_what_the_call_printed():
    result = Result(id="c1", value=42, output=(out("hello\n"), err("oops\n")))
    assert round_trip(result) == result


def test_a_result_with_no_value_round_trips():
    assert round_trip(Result(id="c1")) == Result(id="c1")


def test_an_error_carries_its_traceback():
    error = Error(
        id="c1", message="NameError: name 'x' is not defined", traceback="..."
    )
    assert round_trip(error) == error


def test_a_request_to_the_host_round_trips():
    request = Request(id="r1", method="metrics", arguments={"metrics": ["n"]})
    assert round_trip(request) == request


def test_a_reply_carries_a_value_or_an_error():
    assert round_trip(Reply(id="r1", value=[1, 2])) == Reply(id="r1", value=[1, 2])
    assert round_trip(Reply(id="r1", error="no")) == Reply(id="r1", error="no")


def test_a_request_with_extra_fields_is_refused():
    with pytest.raises(ProtocolError, match="unknown field"):
        decode_message(b'{"type": "request", "id": "r1", "method": "m", "x": 1}\n')


def test_an_unknown_message_type_is_refused():
    with pytest.raises(ProtocolError, match="unknown message type"):
        decode_message(b'{"type": "exec", "id": "c1"}\n')


def test_a_line_that_is_not_json_is_refused():
    # The worker shares stdout with model code until it redirects, so junk on
    # this channel is a real possibility and has to name itself as such.
    with pytest.raises(ProtocolError, match="not a protocol message"):
        decode_message(b"Traceback (most recent call last):\n")


def test_a_line_that_is_not_an_object_is_refused():
    with pytest.raises(ProtocolError, match="not a protocol message"):
        decode_message(b"[1, 2, 3]\n")


def test_a_refusal_does_not_carry_the_whole_line():
    # The line is adversary-chosen and can be megabytes long; it has no
    # business landing whole in a log, a trace, or a model's context.
    with pytest.raises(ProtocolError) as excinfo:
        decode_message(b"!" * (2 * 1024 * 1024) + b"\n")
    assert len(str(excinfo.value)) < 1000


def test_something_that_is_not_a_message_is_refused():
    with pytest.raises(ProtocolError, match="not a message this protocol defines"):
        encode_message("hello")  # pyrefly: ignore[bad-argument-type]


# --- values -----------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [None, True, 0, -1, 3.5, "text", "", ["a", 1, None], {"k": [1, 2]}],
)
def test_a_json_shaped_value_crosses_unchanged(value):
    assert decode_value(encode_value(value)) == value


def test_containers_arrive_in_their_json_shape():
    # `encode_value` alone stores the live object; the documented coercions
    # only happen once JSON actually carries the value, so this goes over
    # the wire.
    result = Result(id="c1", value={"pair": (1, 2), 1: "one"})
    crossed = decode_message(encode_message(result))
    assert isinstance(crossed, Result)
    assert crossed.value == {"pair": [1, 2], "1": "one"}


def test_a_dict_holding_a_frame_crosses_as_its_repr():
    # Containers cross as JSON only when JSON can hold the whole of them; a
    # frame inside a dict costs the dict, not the call.
    pd = pytest.importorskip("pandas")
    crossed = decode_value(encode_value({"frame": pd.DataFrame({"n": [1]})}))
    assert isinstance(crossed, OpaqueValue)
    assert crossed.type_name == "dict"


def test_a_pandas_frame_arrives_as_a_pandas_frame():
    pd = pytest.importorskip("pandas")
    frame = pd.DataFrame({"n": [1, 2, 3], "s": ["a", "b", "c"]})
    crossed = decode_value(encode_value(frame))
    assert isinstance(crossed, pd.DataFrame)
    pd.testing.assert_frame_equal(crossed, frame)


def test_a_polars_frame_arrives_as_a_polars_frame():
    pl = pytest.importorskip("polars")
    frame = pl.DataFrame({"n": [1, 2, 3], "s": ["a", "b", "c"]})
    crossed = decode_value(encode_value(frame))
    assert isinstance(crossed, pl.DataFrame)
    assert crossed.equals(frame)


def test_a_pyarrow_table_arrives_as_a_pyarrow_table():
    pa = pytest.importorskip("pyarrow")
    table = pa.table({"n": [1, 2, 3], "s": ["a", "b", "c"]})
    crossed = decode_value(encode_value(table))
    assert isinstance(crossed, pa.Table)
    assert crossed.equals(table)


def test_a_frame_keeps_its_column_types():
    pd = pytest.importorskip("pandas")
    frame = pd.DataFrame(
        {
            "when": pd.to_datetime(["2026-01-01", "2026-06-30"]),
            "how_many": [1, 2],
            "how_much": [1.5, 2.5],
            "whether": [True, False],
        }
    )
    crossed = decode_value(encode_value(frame))
    assert list(crossed.dtypes) == list(frame.dtypes)


def test_a_frame_with_duplicate_column_names_keeps_its_data():
    # `pd.concat(axis=1)` output is too ordinary to lose: Arrow can hold
    # duplicate field names, so the columns are renamed the way pandas
    # itself would rename them.
    pd = pytest.importorskip("pandas")
    frame = pd.DataFrame([[1, 2]], columns=["a", "a"])
    crossed = decode_value(encode_value(frame))
    assert isinstance(crossed, pd.DataFrame)
    assert crossed.iloc[0].tolist() == [1, 2]
    assert len(set(crossed.columns)) == 2


@pytest.mark.parametrize("missing", ["nan", "na"])
def test_columns_with_no_name_each_keep_their_data(missing: str):
    """A frame read from a file can have several unnamed columns, and each must still cross."""
    pd = pytest.importorskip("pandas")
    # Separate missing objects, since one NaN object reused is equal to itself.
    labels = [float("nan"), float("nan")] if missing == "nan" else [pd.NA, pd.NA]
    frame = pd.DataFrame(
        [[1, 2, 3, 4]], columns=pd.Index([*labels, "nan", "<NA>"], dtype=object)
    )
    crossed = decode_value(encode_value(frame))
    assert crossed.iloc[0].tolist() == [1, 2, 3, 4]
    assert len(set(map(str, crossed.columns))) == 4


@pytest.mark.parametrize(
    "labels",
    [
        [1, True],
        [b"a", "a"],
        [("a", 1), ("a", "1")],
        [("a", None), "('a', None)"],
        ["a", "a", b"\xff"],
    ],
    ids=["equal-in-pandas", "bytes", "tuples", "tuple-with-none", "undecodable"],
)
def test_columns_that_arrow_would_name_alike_each_keep_their_data(labels: list):
    """Labels that differ in pandas but share a field name in Arrow must still cross apart."""
    pd = pytest.importorskip("pandas")
    values = list(range(len(labels)))
    columns = pd.Index(labels, dtype=object, tupleize_cols=False)
    crossed = decode_value(encode_value(pd.DataFrame([values], columns=columns)))
    assert isinstance(crossed, pd.DataFrame)
    assert crossed.iloc[0].tolist() == values
    assert len(set(crossed.columns)) == len(labels)


def test_a_pandas_series_arrives_as_a_one_column_frame():
    pd = pytest.importorskip("pandas")
    crossed = decode_value(encode_value(pd.Series([1, 2, 3], name="n")))
    assert isinstance(crossed, pd.DataFrame)
    assert list(crossed.columns) == ["n"]
    assert crossed["n"].tolist() == [1, 2, 3]


def test_a_polars_series_arrives_as_a_one_column_frame():
    pl = pytest.importorskip("polars")
    crossed = decode_value(encode_value(pl.Series("n", [1, 2, 3])))
    assert isinstance(crossed, pl.DataFrame)
    assert crossed.columns == ["n"]
    assert crossed["n"].to_list() == [1, 2, 3]


def test_a_numpy_integer_result_crosses_as_a_json_number():
    # `df["a"].sum()` is an int64: a JSON number in every respect but its
    # class, and the commonest scalar result in data work.
    np = pytest.importorskip("numpy")
    crossed = decode_value(encode_value(np.int64(6)))
    assert crossed == 6
    assert type(crossed) is int


def test_a_numpy_float_crosses_as_a_json_number():
    np = pytest.importorskip("numpy")
    crossed = decode_value(encode_value(np.float32(2.5)))
    assert crossed == 2.5
    assert type(crossed) is float


def test_a_numpy_array_crosses_as_a_json_list():
    np = pytest.importorskip("numpy")
    crossed = decode_value(encode_value(np.array([[1, 2], [3, 4]])))
    assert crossed == [[1, 2], [3, 4]]


def test_an_object_array_holding_a_deep_value_crosses_as_text():
    # A 0-d object array's `tolist` hands back the object it holds, so the
    # depth check must look at the coerced value, not just the array.
    np = pytest.importorskip("numpy")
    value = []
    for _ in range(60000):
        value = [value]
    array = np.empty((), dtype=object)
    array[()] = value
    crossed = decode_value(encode_value(array))
    assert isinstance(crossed, OpaqueValue)
    assert crossed.type_name == "ndarray"


def test_a_value_that_cannot_cross_arrives_as_its_repr():
    # A REPL shows you the repr of a thing it cannot hand you, and that is
    # what is useful to the model too. Crossing it by reference is what the
    # design forbids; refusing it outright would fail a whole call over a
    # value the model may not even care about.
    crossed = decode_value(encode_value(object()))
    assert isinstance(crossed, OpaqueValue)
    assert crossed.type_name == "object"
    assert crossed.text.startswith("<object object at")


def test_a_value_whose_repr_raises_still_crosses():
    class Hostile:
        def __repr__(self):
            raise RuntimeError("no repr for you")

    crossed = decode_value(encode_value(Hostile()))
    assert isinstance(crossed, OpaqueValue)
    assert crossed.type_name == "Hostile"
    assert "repr raised" in crossed.text


def test_a_value_with_an_enormous_repr_crosses_clipped():
    # A repr is the fallback for everything, so it is the one place an
    # unbounded string can reach the line; it has to arrive clipped, and
    # say how much was left behind.
    class Verbose:
        def __repr__(self):
            return "v" * (_protocol._REPR_TEXT_LIMIT * 3)

    crossed = decode_value(encode_value(Verbose()))
    assert isinstance(crossed, OpaqueValue)
    assert len(crossed.text) < _protocol._REPR_TEXT_LIMIT * 2
    full = f"{_protocol._REPR_TEXT_LIMIT * 3:,}"
    assert crossed.text.endswith(f"[{full} characters in full]")


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(lambda np: np.bool_(True), id="numpy bool"),
        pytest.param(lambda np: np.datetime64("2026-01-01"), id="numpy datetime"),
        pytest.param(lambda np: decimal.Decimal("1.5"), id="decimal"),
    ],
)
def test_a_scalar_json_cannot_hold_stays_a_repr(value):
    # `_coerce_scalar` turns numpy numbers into JSON numbers. These three
    # are deliberately left out: their reprs read well, and any guess at a
    # JSON type would change what the model is shown.
    np = pytest.importorskip("numpy")
    crossed = decode_value(encode_value(value(np)))
    assert isinstance(crossed, OpaqueValue)


def test_an_impossibly_large_integer_crosses_as_text():
    # `json.dumps` refuses an int past the interpreter's digit limit, and
    # `repr` refuses it too; neither may cost the call.
    crossed = decode_value(encode_value(math.factorial(2000)))
    assert isinstance(crossed, OpaqueValue)
    assert crossed.type_name == "int"


def test_nesting_at_the_depth_limit_still_crosses():
    # The envelope adds a few levels above the value, so stay well under
    # the limit: this far down, a container crosses as JSON as always.
    value = []
    for _ in range(_protocol._JSON_DEPTH_LIMIT - 10):
        value = [value]
    assert decode_value(encode_value(value)) == value


def test_a_wide_flat_value_crosses_unchanged():
    # The depth walk is one lazy pass: breadth costs an isinstance per
    # element, never a stack entry per child.
    value = [[] for _ in range(1_000_000)]
    assert decode_value(encode_value(value)) == value


def test_a_deeply_nested_container_crosses_as_text():
    # Built iteratively. Past the protocol's depth limit a container cannot
    # cross as JSON, and `repr` of one this deep raises too — neither may
    # cost the call.
    value = []
    for _ in range(60000):
        value = [value]
    crossed = decode_value(encode_value(value))
    assert isinstance(crossed, OpaqueValue)
    assert crossed.type_name == "list"


def test_a_value_pretending_to_be_a_frame_crosses_as_its_repr():
    # `__class__` is assignable, so `isinstance` is model-controlled input,
    # not proof: the failure has to land in the fallback, not escape it.
    pd = pytest.importorskip("pandas")

    class Fake:
        __class__ = pd.DataFrame

    crossed = decode_value(encode_value(Fake()))
    assert isinstance(crossed, OpaqueValue)


def test_a_value_pretending_to_be_a_series_crosses_as_its_repr():
    pd = pytest.importorskip("pandas")

    class Fake:
        __class__ = pd.Series

    crossed = decode_value(encode_value(Fake()))
    assert isinstance(crossed, OpaqueValue)


def test_a_value_pretending_to_be_opaque_crosses_as_its_repr():
    class Fake:
        __class__ = OpaqueValue  # pyrefly: ignore[bad-override]

    crossed = decode_value(encode_value(Fake()))
    assert isinstance(crossed, OpaqueValue)
    assert crossed.type_name == "Fake"


def test_an_opaque_value_sent_again_crosses_unchanged():
    # A driver hands earlier results back as handles; a second pass over an
    # OpaqueValue must not wrap its repr in another OpaqueValue.
    opaque = OpaqueValue(type_name="object", text="<object object at 0x0>")
    assert decode_value(encode_value(opaque)) == opaque


def test_encoding_a_value_never_asks_it_how_to_pickle_itself():
    # The security property the whole transport exists for: no pickle, in
    # either direction. `pickle.loads` runs the opcodes it is given, so a
    # pickle channel would let model-written code in the worker run code in
    # the parent.
    asked = []

    class Reducible:
        def __reduce__(self):
            asked.append("__reduce__")
            return (object, ())

        def __reduce_ex__(self, protocol):
            asked.append("__reduce_ex__")
            return (object, ())

    encode_value(Reducible())
    assert asked == []


def test_a_payload_with_an_unrecognized_encoding_is_refused():
    with pytest.raises(ProtocolError, match="unknown value encoding"):
        decode_value({"encoding": "pickle", "data": "gASVAA=="})


def test_a_frame_from_a_library_the_protocol_does_not_know_is_refused():
    payload = encode_value(pytest.importorskip("pandas").DataFrame({"n": [1]}))
    with pytest.raises(ProtocolError, match="nosuchframelib"):
        decode_value({**payload, "library": "nosuchframelib"})


def test_a_frame_naming_a_library_the_process_cannot_import_is_refused():
    # `pandas` and `polars` are not runtime dependencies, so a payload
    # naming one can reach a driver that lacks it; that has to be a
    # protocol error, not a `ModuleNotFoundError` escaping the codec.
    pl = pytest.importorskip("polars")
    payload = encode_value(pl.DataFrame({"n": [1]}))

    class BlockPolars:
        def find_spec(self, fullname, path=None, target=None):
            if fullname == "polars":
                raise ModuleNotFoundError("No module named 'polars'")

    removed = sys.modules.pop("polars")
    sys.meta_path.insert(0, BlockPolars())
    try:
        with pytest.raises(ProtocolError, match="malformed value payload"):
            decode_value(payload)
    finally:
        sys.meta_path.pop(0)
        sys.modules["polars"] = removed


def test_handles_ride_across_on_the_call_that_needs_them():
    pd = pytest.importorskip("pandas")
    call = Call(id="c1", code="r1.head()", handles={"r1": pd.DataFrame({"n": [1, 2]})})
    crossed = decode_message(encode_message(call))
    assert isinstance(crossed, Call)
    pd.testing.assert_frame_equal(crossed.handles["r1"], call.handles["r1"])


def test_a_frame_comes_back_as_the_result_of_a_call():
    pd = pytest.importorskip("pandas")
    result = Result(id="c1", value=pd.DataFrame({"n": [1, 2]}))
    crossed = decode_message(encode_message(result))
    assert isinstance(crossed, Result)
    pd.testing.assert_frame_equal(crossed.value, result.value)


# --- the channel's size limits ----------------------------------------------


def test_a_frame_too_large_for_the_channel_crosses_as_its_repr():
    pd = pytest.importorskip("pandas")
    frame = pd.DataFrame({"n": range(10_000_000)})  # ~80 MB as Arrow
    crossed = decode_message(encode_message(Result(id="c1", value=frame, output=(out("kept\n"),))))
    assert isinstance(crossed, Result)
    assert isinstance(crossed.value, OpaqueValue)
    assert crossed.value.type_name == "DataFrame"
    assert printed(crossed) == "kept\n"


def test_a_frame_that_cannot_fit_the_line_is_not_encoded_for_it():
    # Two things stand between a frame and the line it has to fit: base64,
    # which costs a third on top, and the message around it. A frame this
    # size clears STREAM_LIMIT on its own and clears neither, so it must
    # fall back here rather than be encoded and thrown away in the shrink.
    # `encode_message` still decides the outcome; what this saves is the
    # encoding of 47 MiB nobody keeps.
    pd = pytest.importorskip("pandas")
    frame = pd.DataFrame({"n": range(6_200_000)})  # ~47 MiB as Arrow
    assert encode_value(frame)["encoding"] == "repr"
    text = "o" * (_protocol._TEXT_CLIP_LIMIT + 1000)
    line = encode_message(Result(id="c1", value=frame, output=(out(text),)))
    assert len(line) <= STREAM_LIMIT
    crossed = decode_message(line)
    assert isinstance(crossed, Result)
    assert printed(crossed) == text


def test_output_too_large_for_the_channel_is_clipped():
    # stdout holds unbounded model output, so this is reachable without any
    # adversary. The value survives; the output is clipped, and says so.
    result = Result(id="c1", value=42, output=(out("x" * (STREAM_LIMIT + 1000)),))
    line = encode_message(result)
    assert len(line) <= STREAM_LIMIT
    crossed = decode_message(line)
    assert isinstance(crossed, Result)
    assert crossed.value == 42
    assert printed(crossed).endswith("channel limit]")


def test_a_handle_too_large_for_the_channel_crosses_as_its_repr():
    call = Call(id="c1", code="r1", handles={"r1": "x" * (STREAM_LIMIT + 1000)})
    crossed = decode_message(encode_message(call))
    assert isinstance(crossed, Call)
    assert isinstance(crossed.handles["r1"], OpaqueValue)
    assert crossed.handles["r1"].type_name == "str"


def test_a_call_carrying_too_much_code_is_refused():
    # Code is never clipped — a truncated program is worse than an unsent
    # one — so a message with nothing left to shrink is an error.
    with pytest.raises(ProtocolError, match="longer than the channel allows"):
        encode_message(Call(id="c1", code="x" * (STREAM_LIMIT + 1000)))


def test_an_error_message_too_large_for_the_channel_is_clipped():
    # `raise RuntimeError("x" * BIG)` in the worker must not cost the error
    # response itself.
    error = Error(id="c1", message="x" * (STREAM_LIMIT + 1000))
    line = encode_message(error)
    assert len(line) <= STREAM_LIMIT
    crossed = decode_message(line)
    assert isinstance(crossed, Error)
    assert crossed.message.endswith("channel limit]")


def _compressed_frame_payload(rows=12_000_000):
    pa = pytest.importorskip("pyarrow")
    table = pa.table({"z": pa.array([0] * rows, type=pa.int64())})
    sink = pa.BufferOutputStream()
    options = pa.ipc.IpcWriteOptions(compression="zstd")
    with pa.ipc.new_stream(sink, table.schema, options=options) as writer:
        writer.write_table(table)
    return {
        "encoding": "arrow",
        "library": "pyarrow",
        "data": base64.b64encode(sink.getvalue().to_pybytes()).decode("ascii"),
    }


def test_a_compressed_frame_decodes_within_the_default_limit():
    payload = _compressed_frame_payload()
    crossed = decode_value(payload)
    assert crossed.num_rows == 12_000_000


def test_a_compressed_frame_cannot_expand_past_the_decode_limit():
    # A line well under STREAM_LIMIT can decode to orders of magnitude
    # more, and the far end chooses the bytes; the cap has to fire before
    # the allocation, not after.
    payload = _compressed_frame_payload()
    assert len(json.dumps(payload)) < 64 * 1024
    with pytest.raises(ProtocolError, match="more than the channel allows"):
        decode_value(payload, max_frame_bytes=1024 * 1024)


def test_a_crafted_uncompressed_length_is_refused_before_decompression():
    # The uncompressed-length prefix is attacker-controlled, and a hostile
    # worker can write a huge one without ever holding the bytes. Rewrite
    # the bomb's prefix to claim a petabyte: the cap must hold anyway, from
    # the stream's own metadata, before pyarrow sees it.
    payload = _compressed_frame_payload()
    data = base64.b64decode(payload["data"])
    needle = (96_000_000).to_bytes(8, "little")
    at = data.index(needle)
    crafted = data[:at] + (1 << 50).to_bytes(8, "little") + data[at + 8 :]
    with pytest.raises(ProtocolError, match="declared"):
        decode_value({**payload, "data": base64.b64encode(crafted).decode("ascii")})


def test_a_lying_buffer_count_is_refused():
    # The buffers vector's count is attacker-controlled; it must be
    # validated against the message it lives in before it is iterated,
    # or a stream-sized payload can force allocations far past itself.
    payload = _compressed_frame_payload()
    data = base64.b64decode(payload["data"])
    pos, meta, batch = _find_record_batch(data)
    buffers_at = _protocol._table_field(meta, batch, 2)
    assert buffers_at is not None
    count_at = pos + 8 + buffers_at + _protocol._u32(meta, buffers_at)
    patched = data[:count_at] + (2**31).to_bytes(4, "little") + data[count_at + 4 :]
    with pytest.raises(ProtocolError, match="overruns"):
        decode_value({**payload, "data": base64.b64encode(patched).decode("ascii")})


def _find_record_batch(data):
    """(message start, metadata, batch offset) of a stream's first batch."""
    pos = 0
    while True:
        assert _protocol._u32(data, pos) == 0xFFFFFFFF
        length = _protocol._u32(data, pos + 4)
        meta = data[pos + 8 : pos + 8 + length]
        body_length, kind, header = _protocol._ipc_message(meta)
        if kind in (_protocol._DICTIONARY_BATCH, _protocol._RECORD_BATCH):
            assert header is not None
            return pos, meta, header
        pos += 8 + length + body_length


def _patched(data, at, value, size=8):
    raw = value.to_bytes(size, "little", signed=value < 0)
    return data[:at] + raw + data[at + size :]


def _refused(payload, data, match):
    with pytest.raises(ProtocolError, match=match):
        decode_value({**payload, "data": base64.b64encode(data).decode("ascii")})


def test_a_stream_cut_off_inside_its_metadata_is_refused():
    # Every branch below is one flatbuffer edit away from an honest
    # payload, and each must be refused from the metadata alone, before
    # pyarrow is handed the stream.
    payload = _compressed_frame_payload()
    data = base64.b64decode(payload["data"])
    pos, meta, _batch = _find_record_batch(data)
    _refused(payload, data[: pos + 8 + len(meta) // 2], "truncated Arrow IPC metadata")


def test_a_stream_cut_off_before_its_body_is_refused():
    payload = _compressed_frame_payload()
    data = base64.b64decode(payload["data"])
    pos, meta, _batch = _find_record_batch(data)
    _refused(payload, data[: pos + 8 + len(meta)], "truncated Arrow IPC body")


def test_a_batch_message_with_no_header_is_refused():
    payload = _compressed_frame_payload()
    data = base64.b64decode(payload["data"])
    pos, meta, _batch = _find_record_batch(data)
    root = _protocol._u32(meta, 0)
    vtable = root - _protocol._read_int(meta, root, 4, signed=True)
    # Field 2 of a Message is the header the batch lives in; a zero in its
    # vtable slot says the message declares a batch and then omits it.
    _refused(
        payload,
        _patched(data, pos + 8 + vtable + 4 + 2 * 2, 0, size=2),
        "IPC message with no header",
    )


def test_a_dictionary_batch_with_no_record_batch_is_refused():
    pa = pytest.importorskip("pyarrow")
    table = pa.table({"c": pa.array(["x", "y", "x"]).dictionary_encode()})
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    data = sink.getvalue().to_pybytes()
    payload = {"encoding": "arrow", "library": "pyarrow", "data": ""}
    pos, meta, _batch = _find_record_batch(data)
    header_at = _protocol._table_field(meta, _protocol._u32(meta, 0), 2)
    assert header_at is not None
    header = header_at + _protocol._u32(meta, header_at)
    vtable = header - _protocol._read_int(meta, header, 4, signed=True)
    # Field 1 of a DictionaryBatch is the record batch it wraps.
    _refused(
        payload,
        _patched(data, pos + 8 + vtable + 4 + 2 * 1, 0, size=2),
        "dictionary batch with no data",
    )


def test_a_buffer_reaching_past_its_body_is_refused():
    payload = _compressed_frame_payload()
    data = base64.b64decode(payload["data"])
    pos, meta, batch = _find_record_batch(data)
    buffers_at = _protocol._table_field(meta, batch, 2)
    assert buffers_at is not None
    start, _count = _protocol._vector(meta, buffers_at)
    _refused(
        payload,
        _patched(data, pos + 8 + start + 8, 1 << 40),
        "IPC buffer outside its body",
    )


def test_a_buffer_with_a_nonsense_prefix_is_refused():
    payload = _compressed_frame_payload()
    data = base64.b64decode(payload["data"])
    pos, meta, batch = _find_record_batch(data)
    buffers_at = _protocol._table_field(meta, batch, 2)
    assert buffers_at is not None
    start, count = _protocol._vector(meta, buffers_at)
    at = next(
        start + 16 * i
        for i in range(count)
        if _protocol._i64(meta, start + 16 * i + 8) >= 8
    )
    offset = _protocol._i64(meta, at)
    # Only -1 (stored uncompressed) is a legal negative prefix.
    crafted = _patched(data, pos + 8 + len(meta) + offset, -2)
    _refused(payload, crafted, "bad IPC buffer prefix")


def test_a_compressed_buffer_too_short_to_hold_its_prefix_is_refused():
    # A compressed buffer opens with its uncompressed length, so eight of
    # its bytes are not payload. A crafted length below that would have the
    # pre-flight subtract from the running total instead of adding to it.
    payload = _compressed_frame_payload()
    data = base64.b64decode(payload["data"])
    pos, meta, batch = _find_record_batch(data)
    buffers_at = _protocol._table_field(meta, batch, 2)
    assert buffers_at is not None
    start, count = _protocol._vector(meta, buffers_at)
    at = next(
        start + 16 * i + 8
        for i in range(count)
        if _protocol._i64(meta, start + 16 * i + 8) >= 8
    )
    at += pos + 8
    crafted = data[:at] + (4).to_bytes(8, "little") + data[at + 8 :]
    with pytest.raises(ProtocolError, match="shorter than its prefix"):
        decode_value({**payload, "data": base64.b64encode(crafted).decode("ascii")})


def test_a_compressed_stream_with_incompressible_buffers_crosses():
    # pyarrow keeps a buffer that does not compress as raw blocks inside a
    # valid frame; a stream built that way must still cross.
    pa = pytest.importorskip("pyarrow")
    blob = random.Random(0).randbytes(100_000)
    table = pa.table({"b": pa.array([blob] * 4, type=pa.binary())})
    sink = pa.BufferOutputStream()
    options = pa.ipc.IpcWriteOptions(compression="zstd")
    with pa.ipc.new_stream(sink, table.schema, options=options) as writer:
        writer.write_table(table)
    payload = {
        "encoding": "arrow",
        "library": "pyarrow",
        "data": base64.b64encode(sink.getvalue().to_pybytes()).decode("ascii"),
    }
    crossed = decode_value(payload)
    assert crossed.equals(table)


def test_a_dictionary_encoded_frame_round_trips():
    # Categoricals cross as dictionary batches, which wrap a record batch
    # the pre-flight must still account.
    pd = pytest.importorskip("pandas")
    frame = pd.DataFrame({"c": pd.Categorical(["x", "y", "x", "z"])})
    crossed = decode_value(encode_value(frame))
    pd.testing.assert_frame_equal(crossed, frame)


def test_a_dictionary_batch_does_not_pay_for_the_schemas_null_columns():
    # A dictionary batch carries one column of its own, the dictionary's
    # values, and as many rows as the dictionary is long. Charging it for
    # the null columns in the schema would price a frame at whatever its
    # categories happen to number and refuse honest ones.
    pa = pytest.importorskip("pyarrow")
    values = [f"v{i}" for i in range(50_000)]
    fields = [("c", pa.dictionary(pa.int32(), pa.string()))]
    fields += [(f"n{i}", pa.null()) for i in range(2_000)]
    schema = pa.schema(fields)
    # Ten rows drawn from a dictionary of fifty thousand.
    columns = [
        pa.DictionaryArray.from_arrays(
            pa.array(list(range(10)), type=pa.int32()), pa.array(values)
        )
    ]
    columns += [pa.nulls(10, pa.null())] * 2_000
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, schema) as writer:
        writer.write_table(pa.table(columns, schema=schema))
    # 10 rows of 2,000 null columns is 160 KB; the dictionary's own rows
    # would add 800 MB if they were charged the same way.
    _protocol._check_ipc_size(sink.getvalue().to_pybytes(), 16 * 1024 * 1024, True)


def test_a_dictionary_field_is_one_node_however_deep_its_values_go():
    # A record batch holds a dictionary-encoded field as its indices, one
    # node with nothing under it. Read the schema as if the batch carried
    # the type it encodes and every node after it is charged to the wrong
    # field. Nothing under a dictionary reaches pandas a pointer at a
    # time, so the pre-flight has no quarrel with this frame; pandas
    # refuses the categories itself, which is its refusal to make.
    data = _dictionary_of_lists(20_000_000)
    _protocol._check_ipc_size(data, 8 * 1024 * 1024, True)
    payload = {
        "encoding": "arrow",
        "library": "pandas",
        "data": base64.b64encode(data).decode("ascii"),
    }
    with pytest.raises(ProtocolError, match="unhashable|Categorical"):
        decode_value(payload)


def test_a_dictionary_of_nulls_is_charged_for_its_indices():
    # The node a dictionary-encoded field puts in the batch holds its
    # indices, so it costs what an index costs however null the values
    # it points at are.
    pa = pytest.importorskip("pyarrow")
    rows = 2_000_000
    column = pa.DictionaryArray.from_arrays(
        pa.array([0] * rows, type=pa.int32()), pa.nulls(4, pa.null())
    )
    sink = pa.BufferOutputStream()
    batch = pa.record_batch([column], names=["c"])
    with pa.ipc.new_stream(sink, batch.schema) as writer:
        writer.write_batch(batch)
    # Eight megabytes of indices, and nothing for the values behind them.
    _protocol._check_ipc_size(sink.getvalue().to_pybytes(), 16 * 1024 * 1024, True)


def test_a_null_column_after_a_dictionary_is_still_priced():
    # The positions only line up if the walk stops at the dictionary:
    # one node for it, then the next node is this column.
    pa = pytest.importorskip("pyarrow")
    rows = 2_000_000
    table = pa.table(
        {
            "d": pa.array(["x", "y"] * (rows // 2)).dictionary_encode(),
            "n": pa.nulls(rows, pa.null()),
        }
    )
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    with pytest.raises(ProtocolError, match="declared"):
        _protocol._check_ipc_size(sink.getvalue().to_pybytes(), 8 * 1024 * 1024, True)


def _dictionary_of_lists(children):
    """A frame whose categories are lists of nulls, ``children`` in all."""
    pa = pytest.importorskip("pyarrow")
    values = pa.ListArray.from_arrays(
        pa.array([0, children], type=pa.int32()), pa.nulls(children, pa.null())
    )
    column = pa.DictionaryArray.from_arrays(pa.array([0, 0], type=pa.int32()), values)
    table = pa.table({"c": column, "n": pa.nulls(2, pa.null())})
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    return sink.getvalue().to_pybytes()


def test_a_frame_of_nothing_but_none_round_trips():
    # An all-None column crosses as a batch with no buffers at all; the
    # pre-flight prices it at a pointer per row.
    pd = pytest.importorskip("pandas")
    frame = pd.DataFrame({"x": [None] * 1000})
    crossed = decode_value(encode_value(frame))
    pd.testing.assert_frame_equal(crossed, frame)


def _null_frame_payload(columns, rows):
    pa = pytest.importorskip("pyarrow")
    schema = pa.schema([(f"c{i}", pa.null()) for i in range(columns)])
    table = pa.table([pa.nulls(rows, pa.null())] * columns, schema=schema)
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, schema) as writer:
        writer.write_table(table)
    return {
        "encoding": "arrow",
        "library": "pandas",
        "data": base64.b64encode(sink.getvalue().to_pybytes()).decode("ascii"),
    }


def test_a_wide_all_null_frame_is_priced_by_its_cells():
    # Null columns carry no buffers, so a frame of them is kilobytes on the
    # wire and a pointer per cell once pandas holds it: 10M cells here. The
    # cap has to count the columns, not just the rows.
    payload = _null_frame_payload(columns=2_000, rows=5_000)
    assert len(payload["data"]) < 1024 * 1024
    with pytest.raises(ProtocolError, match="declared"):
        # Named directly: the runtime backstop refuses this frame too, and
        # the point of the pre-flight is refusing it before pyarrow reads.
        _protocol._check_ipc_size(
            base64.b64decode(payload["data"]), 8 * 1024 * 1024, True
        )
    with pytest.raises(ProtocolError, match="more than the channel allows"):
        decode_value(payload, max_frame_bytes=8 * 1024 * 1024)


def test_null_columns_beside_a_real_one_are_priced_too():
    # The all-null batch is the obvious shape, but one real column is
    # enough to put buffers in the batch; the null columns beside it still
    # cost a pointer per cell.
    pa = pytest.importorskip("pyarrow")
    rows = 5_000
    fields = [("real", pa.int64())] + [(f"c{i}", pa.null()) for i in range(2_000)]
    schema = pa.schema(fields)
    columns = [pa.array([0] * rows, type=pa.int64())]
    columns += [pa.nulls(rows, pa.null())] * 2_000
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, schema) as writer:
        writer.write_table(pa.table(columns, schema=schema))
    data = sink.getvalue().to_pybytes()
    payload = {
        "encoding": "arrow",
        "library": "pandas",
        "data": base64.b64encode(data).decode("ascii"),
    }
    with pytest.raises(ProtocolError, match="declared"):
        _protocol._check_ipc_size(data, 8 * 1024 * 1024, True)
    with pytest.raises(ProtocolError, match="more than the channel allows"):
        decode_value(payload, max_frame_bytes=8 * 1024 * 1024)


def test_null_columns_hidden_behind_a_string_column_are_priced():
    # What a column costs cannot be read off the batch: a string field has
    # one field node and three buffers, so counting either against the
    # other lets one of them stand in for two null columns. The schema is
    # the only thing that says which columns are free on the wire.
    pa = pytest.importorskip("pyarrow")
    rows = 5_000
    nulls = 4_000
    fields = [(f"s{i}", pa.string()) for i in range(2_000)]
    fields += [(f"n{i}", pa.null()) for i in range(nulls)]
    schema = pa.schema(fields)
    columns = [pa.array([""] * rows, type=pa.string())] * 2_000
    columns += [pa.nulls(rows, pa.null())] * nulls
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, schema) as writer:
        writer.write_table(pa.table(columns, schema=schema))
    data = sink.getvalue().to_pybytes()
    with pytest.raises(ProtocolError, match="declared"):
        _protocol._check_ipc_size(data, 64 * 1024 * 1024, True)


def _schema_fields_count_at(data):
    """Where the count of the schema's top-level fields vector lives."""
    length = _protocol._u32(data, 4)
    meta = data[8 : 8 + length]
    _body, kind, header = _protocol._ipc_message(meta)
    assert kind == _protocol._SCHEMA and header is not None
    fields_at = _protocol._table_field(meta, header, 1)
    assert fields_at is not None
    return 8 + fields_at + _protocol._u32(meta, fields_at)


def test_a_lying_field_count_is_refused():
    # The schema says which columns are free on the wire, so its own
    # counts are attacker-controlled too: each entry is a four-byte offset
    # and they must all fit in the message that declares them. Only a
    # frame bound for pandas is read this closely, so ask for one.
    payload = {**_compressed_frame_payload(), "library": "pandas"}
    data = base64.b64decode(payload["data"])
    at = _schema_fields_count_at(data)
    _refused(payload, _patched(data, at, 2**31, size=4), "field count overruns")


def _nodes_vector_at(data):
    """(message start, metadata, offset of the node vector's count)."""
    pos, meta, batch = _find_record_batch(data)
    nodes_at = _protocol._table_field(meta, batch, 1)
    assert nodes_at is not None
    return pos, meta, batch, pos + 8 + nodes_at + _protocol._u32(meta, nodes_at)


def test_a_lying_node_count_is_refused():
    # The node vector's count is the far end's to choose, like every other
    # count in the message, and 16 bytes an entry must fit inside it.
    payload = _null_frame_payload(columns=4, rows=1_000)
    data = base64.b64decode(payload["data"])
    *_rest, at = _nodes_vector_at(data)
    _refused(payload, _patched(data, at, 2**31, size=4), "node count overruns")


def test_a_batch_short_of_the_nodes_its_schema_names_is_refused():
    # The schema says which node positions are null fields; a batch that
    # stops before one of them has no length to charge it by.
    payload = _null_frame_payload(columns=4, rows=1_000)
    data = base64.b64decode(payload["data"])
    *_rest, at = _nodes_vector_at(data)
    _refused(payload, _patched(data, at, 1, size=4), "short of its schema")


def test_a_batch_with_no_field_nodes_at_all_is_refused():
    payload = _null_frame_payload(columns=4, rows=1_000)
    data = base64.b64decode(payload["data"])
    pos, meta, batch, _at = _nodes_vector_at(data)
    vtable = batch - _protocol._read_int(meta, batch, 4, signed=True)
    # Field 1 of a RecordBatch is the vector of field nodes.
    crafted = _patched(data, pos + 8 + vtable + 4 + 2 * 1, 0, size=2)
    _refused(payload, crafted, "no field nodes")


def test_a_null_column_costs_only_the_frame_that_pays_for_it():
    # Arrow holds a null column as a length; only pandas gives every cell
    # a pointer. The same bytes are a small pyarrow table and a frame
    # past the cap, and this module writes them itself, so refusing them
    # for every destination would refuse what it just encoded.
    pa = pytest.importorskip("pyarrow")
    payload = encode_value(pa.table({"n": pa.nulls(200_000_000, pa.null())}))
    assert payload["encoding"] == "arrow"
    assert len(payload["data"]) < 1024
    assert decode_value(payload).num_rows == 200_000_000
    with pytest.raises(ProtocolError, match="more than the channel allows"):
        decode_value({**payload, "library": "pandas"})


def test_a_schema_nested_past_what_the_walk_holds_is_refused():
    # One iterator per level, so the depth is capped. pyarrow writes a
    # schema this deep and then refuses to read it back; the cap means
    # the refusal is this module's, before any of it is decoded.
    pa = pytest.importorskip("pyarrow")
    kind = pa.null()
    for _ in range(_protocol._SCHEMA_DEPTH_LIMIT + 2):
        kind = pa.list_(kind)
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, pa.schema([("c", kind)])):
        pass
    with pytest.raises(ProtocolError, match="nests too deep"):
        _protocol._check_ipc_size(sink.getvalue().to_pybytes(), 1024**3, True)


def test_a_node_claiming_a_negative_length_is_refused():
    # A null field is priced by the length its own node declares, and that
    # is signed on the wire: a negative one would pay the batch back for
    # the buffers beside it and carry the rest in under the cap.
    payload = _null_frame_payload(columns=4, rows=1_000)
    data = base64.b64decode(payload["data"])
    pos, meta, batch = _find_record_batch(data)
    nodes_at = _protocol._table_field(meta, batch, 1)
    assert nodes_at is not None
    start, _count = _protocol._vector(meta, nodes_at)
    _refused(payload, _patched(data, pos + 8 + start, -(1 << 40)), "negative length")


def _nested_null_stream(children):
    """One row of ``list<null>``, holding ``children`` nulls."""
    pa = pytest.importorskip("pyarrow")
    offsets = pa.array([0, children], type=pa.int32())
    column = pa.ListArray.from_arrays(offsets, pa.nulls(children, pa.null()))
    table = pa.table({"c": column})
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    return sink.getvalue().to_pybytes()


def test_a_nested_null_column_is_priced_by_what_it_unpacks_to():
    # A row of `list<null>` is an offsets buffer and nothing else, so the
    # batch's own row count says one row and the wire says a few hundred
    # bytes. The child node is where the twenty million nulls are
    # declared, and pandas gives every one of them a pointer.
    data = _nested_null_stream(20_000_000)
    assert len(data) < 1024
    with pytest.raises(ProtocolError, match="declared"):
        _protocol._check_ipc_size(data, 8 * 1024 * 1024, True)


def test_the_runtime_backstop_prices_nested_nulls_too():
    pa = pytest.importorskip("pyarrow")
    data = _nested_null_stream(20_000_000)
    reader = pa.ipc.open_stream(pa.py_buffer(data))
    with pytest.raises(ProtocolError, match="more than the channel allows"):
        _protocol._read_capped(reader, pa, 8 * 1024 * 1024, True)


def test_a_nested_null_column_still_crosses_when_it_fits():
    # The charge is by cell, not by nesting: a small list of nulls is a
    # small frame and has to arrive as one.
    pd = pytest.importorskip("pandas")
    pytest.importorskip("pyarrow")
    data = _nested_null_stream(1_000)
    crossed = decode_value(
        {
            "encoding": "arrow",
            "library": "pandas",
            "data": base64.b64encode(data).decode("ascii"),
        }
    )
    assert isinstance(crossed, pd.DataFrame)
    assert len(crossed["c"][0]) == 1_000


def test_the_runtime_backstop_prices_null_columns_too():
    # `_read_capped` is the backstop for a stream whose metadata lies, and
    # Arrow reports a null column as zero bytes; if it trusted that, it
    # would agree with the pre-flight's blind spot instead of catching it.
    pa = pytest.importorskip("pyarrow")
    payload = _null_frame_payload(columns=2_000, rows=5_000)
    data = base64.b64decode(payload["data"])
    reader = pa.ipc.open_stream(pa.py_buffer(data))
    with pytest.raises(ProtocolError, match="more than the channel allows"):
        _protocol._read_capped(reader, pa, 8 * 1024 * 1024, True)


async def test_the_frame_limit_applies_to_lines_read_from_the_channel():
    pa = pytest.importorskip("pyarrow")
    table = pa.table({"z": pa.array([0] * 12_000_000, type=pa.int64())})
    sink = pa.BufferOutputStream()
    options = pa.ipc.IpcWriteOptions(compression="zstd")
    with pa.ipc.new_stream(sink, table.schema, options=options) as writer:
        writer.write_table(table)
    line = json.dumps(
        {
            "type": "result",
            "id": "c1",
            "value": {
                "encoding": "arrow",
                "library": "pyarrow",
                "data": base64.b64encode(sink.getvalue().to_pybytes()).decode("ascii"),
            },
        }
    ).encode() + b"\n"
    reader = asyncio.StreamReader(limit=STREAM_LIMIT)
    reader.feed_data(line)
    reader.feed_eof()
    with pytest.raises(ProtocolError, match="more than the channel allows"):
        await read_message(reader, max_frame_bytes=1024 * 1024)


# --- the channel ------------------------------------------------------------


def reader_for(*messages, limit=STREAM_LIMIT, eof=True):
    reader = asyncio.StreamReader(limit=limit)
    for message in messages:
        reader.feed_data(encode_message(message))
    if eof:
        reader.feed_eof()
    return reader


async def test_messages_are_read_back_one_at_a_time():
    reader = reader_for(Ready(), Result(id="c1", value=1))
    assert await read_message(reader) == Ready()
    assert await read_message(reader) == Result(id="c1", value=1)


async def test_the_end_of_the_channel_reads_as_no_message():
    # The worker dying is the ordinary way this happens, so it is an answer
    # rather than an exception.
    assert await read_message(reader_for()) is None


async def test_a_frame_larger_than_a_default_stream_buffer_still_crosses():
    pd = pytest.importorskip("pandas")
    frame = pd.DataFrame({"n": range(50_000)})
    message = Result(id="c1", value=frame)
    assert len(encode_message(message)) > 64 * 1024
    crossed = await read_message(reader_for(message))
    assert isinstance(crossed, Result)
    pd.testing.assert_frame_equal(crossed.value, frame)


async def test_a_message_past_the_channel_limit_breaks_the_channel():
    # An overrun is not a junk line: the reader has discarded bytes up to an
    # offset the far end chose, so no later message boundary can be trusted.
    reader = asyncio.StreamReader(limit=1024)
    reader.feed_data(b"x" * 4096 + b"\n")
    reader.feed_data(encode_message(Result(id="attacker-chosen", value="resync")))
    reader.feed_eof()
    with pytest.raises(ChannelError, match="longer than the channel allows"):
        await read_message(reader)
    with pytest.raises(ChannelError, match="must be abandoned"):
        await read_message(reader)


async def test_a_junk_line_does_not_break_the_channel():
    # The recoverable counterpart: only the bad message is lost.
    reader = asyncio.StreamReader(limit=STREAM_LIMIT)
    reader.feed_data(b"print() leaked onto the channel\n")
    reader.feed_data(encode_message(Ready()))
    reader.feed_eof()
    with pytest.raises(ProtocolError, match="not a protocol message"):
        await read_message(reader)
    assert await read_message(reader) == Ready()


async def open_channel(limit=STREAM_LIMIT):
    """A real pipe, the shape the driver will hold onto the worker."""
    read_fd, write_fd = os.pipe()
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=limit)
    read_transport, _ = await loop.connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), os.fdopen(read_fd, "rb")
    )
    write_transport, protocol = await loop.connect_write_pipe(
        asyncio.streams.FlowControlMixin, os.fdopen(write_fd, "wb")
    )
    writer = asyncio.StreamWriter(write_transport, protocol, None, loop)
    return reader, writer, read_transport


async def test_a_message_written_to_a_pipe_is_read_back_from_it():
    reader, writer, read_transport = await open_channel()
    await write_message(writer, Call(id="c1", code="x = 1"))
    await write_message(writer, Ready())
    assert await read_message(reader) == Call(id="c1", code="x = 1")
    assert await read_message(reader) == Ready()
    writer.close()
    read_transport.close()


async def test_writing_after_the_far_end_is_gone_fails():
    # The worker dying mid-call is the ordinary way this happens; the write
    # has to say so, not hang or succeed into the void.
    _reader, writer, read_transport = await open_channel()
    read_transport.close()
    try:
        with pytest.raises(ConnectionError):
            for _ in range(10):
                await write_message(writer, Ready())
                await asyncio.sleep(0)
    finally:
        writer.close()


def test_a_broken_channel_is_not_a_malformed_message():
    # A driver that tolerates junk lines catches `ProtocolError` around the
    # read; losing the message boundaries has to get past that catch.
    assert not issubclass(ChannelError, ProtocolError)
    assert not issubclass(ProtocolError, ChannelError)


def test_the_protocol_module_speaks_for_itself_without_commons():
    # The worker imports this module directly, under `-I`, with only its own
    # directory on the path: importing `commons` there would pull the agent's
    # dependencies into a process whose whole point is to hold nothing.
    directory = str(Path(_protocol.__file__).parent)
    probe = (
        "import sys, json;"
        f"sys.path.insert(0, {directory!r});"
        "import _protocol;"
        "print(json.dumps(sorted(m for m in sys.modules if m.startswith('commons'))))"
    )
    completed = subprocess.run(
        [*worker_command("-c"), probe],
        env=worker_env(tempfile.gettempdir()),
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout) == []


# --- malformed input --------------------------------------------------------

# Everything the driver reads was written by a process running model-written
# code, so a line that is the wrong shape has to name itself rather than
# surface as a `KeyError` from somewhere inside the codec.


def test_a_message_whose_type_is_not_a_name_is_refused():
    with pytest.raises(ProtocolError, match="unknown message type"):
        decode_message(b'{"type": [], "id": "c1"}\n')


def test_a_message_missing_a_field_its_type_needs_is_refused():
    with pytest.raises(ProtocolError, match="malformed call message"):
        decode_message(b'{"type": "call", "id": "c1"}\n')


def test_a_message_with_a_field_its_type_does_not_have_is_refused():
    with pytest.raises(ProtocolError, match="malformed ready message"):
        decode_message(b'{"type": "ready", "pid": 1}\n')


def test_a_value_payload_missing_its_contents_is_refused():
    with pytest.raises(ProtocolError, match="malformed value payload"):
        decode_value({"encoding": "json"})


def test_a_value_payload_that_is_not_a_payload_is_refused():
    with pytest.raises(ProtocolError, match="unknown value encoding"):
        decode_value("just a string")


def test_handles_that_are_not_a_mapping_are_refused():
    with pytest.raises(ProtocolError, match="malformed call message"):
        decode_message(b'{"type": "call", "id": "c1", "code": "x", "handles": "no"}\n')


def test_a_message_field_of_the_wrong_type_is_refused():
    # A driver keys its in-flight call on the id, so an id that is not a
    # string fails later, somewhere with no idea where the value came from.
    with pytest.raises(ProtocolError, match="malformed result message"):
        decode_message(b'{"type": "result", "id": {}}\n')


def test_a_line_that_is_not_utf_8_is_refused():
    with pytest.raises(ProtocolError, match="not a protocol message"):
        decode_message(b'{"type": "ready\xff"}\n')


def test_a_deeply_nested_line_is_refused():
    # Hostile nesting is a bad line, not an escape from the codec. Before
    # 3.14 `json.loads` itself raised `RecursionError` for this; now that
    # its parser is iterative, the protocol's own depth limit refuses it.
    line = (
        b'{"type": "result", "id": "c1", "value": {"encoding": "json", "data": '
        + b"[" * 120000
        + b"]" * 120000
        + b"}}"
    )
    with pytest.raises(ProtocolError, match="not a protocol message"):
        decode_message(line)


def test_a_frame_arrow_cannot_hold_crosses_as_its_repr():
    # The fallback is the whole codec's contract, and a frame is not exempt:
    # one unconvertible column should cost the value, not the call.
    pd = pytest.importorskip("pandas")

    class Unconvertible:
        def __repr__(self):
            return "<unconvertible>"

    frame = pd.DataFrame({"o": [Unconvertible(), Unconvertible()]})
    crossed = decode_value(encode_value(frame))
    assert isinstance(crossed, OpaqueValue)
    assert crossed.type_name == "DataFrame"


def test_a_frame_of_a_type_arrow_has_no_mapping_for_crosses_as_its_repr():
    # Arrow says "invalid" for a value it cannot infer a type for and "not
    # implemented" for a type it knows and does not carry. Complex numbers
    # are the second kind, and the fallback owes them the same treatment.
    pd = pytest.importorskip("pandas")
    frame = pd.DataFrame({"z": [1 + 2j, 3 + 4j]})
    crossed = decode_value(encode_value(frame))
    assert isinstance(crossed, OpaqueValue)
    assert crossed.type_name == "DataFrame"


def test_a_frame_the_named_library_refuses_to_hold_is_refused():
    # The library name and the bytes are chosen separately by the far end,
    # so they need not agree: polars has no room for a duplicate column
    # name that Arrow and pandas both allow. Its refusal is a plain
    # `Exception`, and it has to arrive as a `ProtocolError` anyway.
    pa = pytest.importorskip("pyarrow")
    pytest.importorskip("polars")
    schema = pa.schema([("a", pa.int64()), ("a", pa.int64())])
    table = pa.table([pa.array([1, 2]), pa.array([3, 4])], schema=schema)
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, schema) as writer:
        writer.write_table(table)
    with pytest.raises(ProtocolError, match="malformed value payload"):
        decode_value(
            {
                "encoding": "arrow",
                "library": "polars",
                "data": base64.b64encode(sink.getvalue().to_pybytes()).decode("ascii"),
            }
        )


@pytest.mark.parametrize(
    "data",
    ["!!!!", base64.b64encode(b"not an arrow stream").decode()],
    ids=["not base64", "not arrow"],
)
def test_a_malformed_arrow_payload_is_refused(data):
    with pytest.raises(ProtocolError, match="malformed value payload"):
        decode_value({"encoding": "arrow", "library": "pandas", "data": data})


# --- output -----------------------------------------------------------------


def _png(width: int, height: int) -> bytes:
    """The smallest byte string a plot accepts: a signature and an IHDR chunk."""
    ihdr = (
        b"IHDR"
        + width.to_bytes(4, "big")
        + height.to_bytes(4, "big")
        + b"\x08\x06\x00\x00\x00"
    )
    return b"\x89PNG\r\n\x1a\n" + len(ihdr[4:]).to_bytes(4, "big") + ihdr + b"\x00" * 4


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _output_line(*segments, kind: str = "result") -> bytes:
    body = {"type": kind, "id": "c1", "output": list(segments)}
    if kind == "error":
        body["message"] = "x"
    return json.dumps(body).encode() + b"\n"


def _plot_segment(png=None, display_png=None, **extra) -> dict:
    image = _b64(_png(2, 2))
    return {
        "type": "plot",
        "png": image if png is None else png,
        "display_png": image if display_png is None else display_png,
        **extra,
    }


SMALL_PLOT = Plot(png=_png(640, 480), display_png=_png(1280, 960))


def _big_plot(size: int) -> Plot:
    data = _png(2, 2) + b"\x00" * size
    return Plot(png=data, display_png=data)


def test_output_keeps_text_and_plots_in_the_order_they_happened():
    result = Result(
        id="c1", output=(out("before\n"), SMALL_PLOT, err("warn\n"), out("after\n"))
    )
    assert round_trip(result) == result


def test_an_error_includes_the_output_from_before_it():
    # What was written and drawn before the exception is still worth
    # showing, as in R.
    error = Error(id="c1", message="ValueError: late", output=(out("x\n"), SMALL_PLOT))
    assert round_trip(error) == error


def test_a_plot_reports_the_size_of_its_model_image():
    assert (SMALL_PLOT.width, SMALL_PLOT.height) == (640, 480)


@pytest.mark.parametrize("kind", ["result", "error"])
@pytest.mark.parametrize(
    "segment",
    [
        {"type": "text", "stream": "stdin", "text": "x"},
        {"type": "text", "stream": "stdout", "text": 3},
        {"type": "text", "stream": "stdout", "text": "x", "extra": 1},
        {"type": "image"},
        "text",
    ],
    ids=["bad-stream", "bad-text", "extra-field", "unknown-type", "not-a-mapping"],
)
def test_an_output_segment_of_the_wrong_shape_is_refused(kind, segment):
    with pytest.raises(ProtocolError, match="malformed"):
        decode_message(_output_line(segment, kind=kind))


def test_output_that_is_not_a_list_is_refused():
    line = b'{"type": "result", "id": "c1", "output": "no"}\n'
    with pytest.raises(ProtocolError, match="malformed result message"):
        decode_message(line)


def test_more_output_segments_than_a_reply_may_have_are_refused():
    segment = {"type": "text", "stream": "stdout", "text": "x"}
    with pytest.raises(ProtocolError, match="malformed result message"):
        decode_message(_output_line(*[segment] * (OUTPUT_LIMIT + 1)))


def test_more_plots_than_a_call_may_draw_are_refused():
    with pytest.raises(ProtocolError, match="more than"):
        decode_message(_output_line(*[_plot_segment()] * (PLOT_LIMIT + 1)))


@pytest.mark.parametrize("kind", ["result", "error"])
@pytest.mark.parametrize(
    "png",
    [
        "iVBORw0KGgo=",
        _b64(b"<svg/>"),
        "not base64!",
        _b64(_png(0, 10)),
        _b64(_png(PLOT_EDGE_LIMIT + 1, 10)),
        12,
    ],
    ids=[
        "signature-only",
        "not-a-png",
        "not-base64",
        "zero-width",
        "too-wide",
        "not-a-string",
    ],
)
def test_a_plot_image_the_protocol_cannot_vouch_for_is_refused(kind, png):
    with pytest.raises(ProtocolError, match="malformed plot"):
        decode_message(_output_line(_plot_segment(png=png), kind=kind))


def test_a_plot_with_a_field_it_does_not_have_is_refused():
    with pytest.raises(ProtocolError, match="malformed plot"):
        decode_message(_output_line(_plot_segment(alt="hi")))


def test_plots_past_the_byte_budget_are_refused_at_decode():
    # The worker keeps to the budget, but it runs model code.
    image = _b64(_png(2, 2) + b"\x00" * (PLOT_BYTES_LIMIT // 2))
    with pytest.raises(ProtocolError, match="plots exceed"):
        decode_message(_output_line(_plot_segment(png=image, display_png=image)))


def test_plots_past_their_byte_budget_are_dropped_before_encoding():
    # The answer is worth more than the pictures: the value and the text
    # stay, in order, and a note at the end says what was lost.
    result = Result(
        id="c1",
        value=42,
        output=(out("a\n"), _big_plot(PLOT_BYTES_LIMIT // 2), out("b\n")),
    )
    crossed = decode_message(encode_message(result))
    assert isinstance(crossed, Result)
    assert crossed.value == 42
    assert crossed.output[:2] == (out("a\n"), out("b\n"))
    assert crossed.output[-1] == err(_protocol._PLOT_DROP_NOTE)


def test_dropping_plots_leaves_output_that_fits_unclipped():
    text = "e" * (2 * 1024 * 1024)
    result = Result(id="c1", output=(err(text), _big_plot(PLOT_BYTES_LIMIT // 2)))
    crossed = decode_message(encode_message(result))
    assert printed(crossed, "stderr").startswith(text)


def test_each_stream_is_clipped_on_its_own_and_in_place():
    # Clipping cuts a stream where it crosses the limit and drops its later
    # text; the other stream, and what came after, keep their places.
    big = "o" * (STREAM_LIMIT // 2)
    result = Result(
        id="c1",
        output=(out(big), err("warn\n"), out(big), SMALL_PLOT, err("late\n")),
    )
    crossed = decode_message(encode_message(result))
    assert isinstance(crossed, Result)
    first, warn, plot, late = crossed.output
    assert isinstance(first, Text)
    assert first.text.endswith(_protocol._TRUNCATION_NOTE)
    assert len(first.text) == _protocol._TEXT_CLIP_LIMIT + len(_protocol._TRUNCATION_NOTE)
    assert (warn, plot, late) == (err("warn\n"), SMALL_PLOT, err("late\n"))


def test_the_note_about_dropped_plots_survives_clipped_output():
    result = Result(
        id="c1",
        output=(
            err("e" * (STREAM_LIMIT // 2)),
            out("o" * (STREAM_LIMIT // 2)),
            _big_plot(PLOT_BYTES_LIMIT // 2),
        ),
    )
    crossed = decode_message(encode_message(result))
    assert isinstance(crossed, Result)
    assert plots(crossed) == []
    assert crossed.output[-1] == err(_protocol._PLOT_DROP_NOTE)


def test_an_error_whose_plots_are_dropped_says_so_in_its_output():
    error = Error(
        id="c1",
        message="ValueError: x",
        traceback="t" * (STREAM_LIMIT // 2),
        output=(_big_plot(PLOT_BYTES_LIMIT // 2),),
    )
    crossed = decode_message(encode_message(error))
    assert isinstance(crossed, Error)
    assert crossed.output == (err(_protocol._PLOT_DROP_NOTE),)


def test_plots_within_budget_give_way_to_a_value_that_would_overflow():
    # The answer is worth more than the pictures, even when the pictures
    # alone would have fit.
    pd = pytest.importorskip("pandas")
    plot_bytes = _png(2, 2) + os.urandom(PLOT_BYTES_LIMIT // 2 - 64)
    plot = Plot(png=plot_bytes, display_png=plot_bytes)
    # About 37 MB: it fits the line alone, and not alongside the plots.
    frame = pd.DataFrame({"b": [os.urandom(1024).hex() for _ in range(18_000)]})
    crossed = decode_message(encode_message(Result(id="c1", value=frame, output=(plot,))))
    assert isinstance(crossed, Result)
    assert plots(crossed) == []
    pd.testing.assert_frame_equal(crossed.value, frame)


def test_a_reply_with_extra_fields_is_refused():
    with pytest.raises(ProtocolError, match="unknown field"):
        decode_message(b'{"type": "reply", "id": "r1", "error": "", "x": 1}\n')


def test_a_request_without_a_method_is_refused():
    with pytest.raises(ProtocolError, match="method"):
        decode_message(b'{"type": "request", "id": "r1"}\n')


def test_renamed_duplicate_columns_miss_every_existing_name():
    # `a`, `a`, `a.1` must not become two `a.1`, which Arrow refuses.
    pd = pytest.importorskip("pandas")
    frame = pd.DataFrame([[1, 2, 3]], columns=["a", "a", "a.1"])
    crossed = decode_message(encode_message(Result(id="c1", value=frame)))
    assert isinstance(crossed, Result)
    assert list(crossed.value.columns) == ["a", "a.2", "a.1"]
    assert crossed.value.iloc[0].tolist() == [1, 2, 3]
