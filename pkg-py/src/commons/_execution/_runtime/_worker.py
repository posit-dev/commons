"""The worker process's entry point: sandbox itself, then answer calls.

Launched by the driver as ``python -I -u _worker.py NETWORK PROTECTION`` with
its working directory set to a scratch directory and its environment reduced
to an allowlist. Nothing here may import ``commons``: this process runs
model-written code and is deliberately kept free of the agent's dependencies.
The sibling runtime modules and ``_protocol`` (one directory up) are imported
by path.

The protocol channel is claimed at the file-descriptor level before any
other startup step: duplicates of fds 0 and 1 become the channel, and the
model-visible fds are pointed at sinks. Model code that writes straight to
fd 1 (``os.write``, a C extension, a thread still printing after its call
returned) goes to the sink rather than mid-message on the channel, and a
thread reading fd 0 gets EOF rather than the next call's bytes. The
sys-level redirection in ``_repl`` cannot close those holes; these are
closed by construction, for the process's whole life. The sibling modules
are imported before the claim, so none of them may print at import.

fd 2 stays attached until the sandbox is engaged and the ready announcement
is sent, so a startup failure can still reach the driver's diagnostics. Model
code never runs before then.
"""

from __future__ import annotations

import itertools
import json
import os
import signal
import sys
import threading
import warnings

# The channel takeover runs before the sandbox, which needs the protocol fds
# preserved across its fd sweep.
_PROTOCOL_IN = -1
_PROTOCOL_OUT = -1


def _claim_protocol_channel() -> tuple[int, int]:
    """Dup fds 0 and 1 for the protocol and point the model-visible ones at sinks."""
    protocol_in = os.dup(0)
    protocol_out = os.dup(1)
    source = os.open(os.devnull, os.O_RDONLY)
    os.dup2(source, 0)
    if source > 2:
        os.close(source)
    sink = os.open(os.devnull, os.O_WRONLY)
    os.dup2(sink, 1)
    if sink > 2:
        os.close(sink)
    return protocol_in, protocol_out


def _silence_stderr() -> None:
    """Point fd 2 at fd 1's sink, once startup diagnostics no longer need it.

    A dup rather than a fresh ``/dev/null`` open: on Linux this runs after
    the sandbox engaged, and ``/dev`` is outside its roots.
    """
    os.dup2(1, 2)


# Isolated mode leaves even this script's own directory off the path, so
# both it (for the sibling runtime modules) and its parent (for the
# protocol, which lives next to the driver) are added by hand.
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))
sys.path.insert(0, _HERE)

# Imported by bare name from directories put on sys.path at runtime, which
# static analysis cannot follow.
import _limits  # pyrefly: ignore[missing-import]
import _plots  # pyrefly: ignore[missing-import]
import _protocol  # pyrefly: ignore[missing-import]
import _repl  # pyrefly: ignore[missing-import]


def _sandbox_roots() -> tuple[list[str], list[str]]:
    """The read and write roots the sandbox is engaged with.

    The read roots cover the interpreter, its standard library, and every
    directory on the import path, plus the operating-system roots a
    process cannot start up without. The write root is the scratch
    directory alone, which is the working directory the driver launched
    this process into. Sandboxes match symlink-free paths, so each root's
    resolved spelling is granted alongside the original.
    """
    roots = [sys.prefix, sys.base_prefix, sys.exec_prefix]
    roots.extend(path for path in sys.path if path)
    if sys.platform == "darwin":
        roots.extend(
            [
                "/usr",
                "/bin",
                "/sbin",
                "/System",
                "/Library",
                "/private/etc",
                "/private/var/db",
                "/opt",
                "/dev",
            ]
        )
    else:
        roots.extend(["/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc", "/opt"])
    read_roots = []
    for root in roots:
        for spelling in (root, os.path.realpath(root)):
            if os.path.isdir(spelling) and spelling not in read_roots:
                read_roots.append(spelling)
    scratch = os.getcwd()
    write_roots = list(dict.fromkeys((scratch, os.path.realpath(scratch))))
    return read_roots, write_roots


def _engage_sandbox(network: str, protection: str) -> None:
    """Restrict this process, permanently, before any model-written code runs.

    Guardrails mode engages no sandbox: it exists so a host commons cannot
    protect can still run, and it provides no security boundary. It
    installs best-effort checks on the same roots and network access
    instead (see ``_guardrails``), consulted only while model code runs.
    The address-space cap applies in both modes; it is a plain rlimit that
    protects the host from a runaway allocation. The order
    below is fixed by the mechanisms themselves: the user-namespace
    fallback must precede the seccomp filter that would screen its mount
    and unshare calls, and the filter goes last because nothing may widen
    access after it.
    """
    _limits.apply_address_space_limit()
    read_roots, write_roots = _sandbox_roots()
    if protection == "guardrails":
        import _guardrails  # pyrefly: ignore[missing-import]

        _guardrails.engage(
            read_roots, write_roots, network=network, active=lambda: _in_call
        )
        return
    if sys.platform == "darwin":
        import _seatbelt  # pyrefly: ignore[missing-import]

        _seatbelt.engage_seatbelt(read_roots, write_roots, network=network)
        return
    import _landlock  # pyrefly: ignore[missing-import]
    import _seccomp  # pyrefly: ignore[missing-import]
    import _userns  # pyrefly: ignore[missing-import]

    # Read from /proc/self/exe, which the filesystem sandbox may hide.
    _seccomp.current_arch()
    if _landlock.engage(read_roots, write_roots) is None:
        _userns.engage(
            read_roots,
            write_roots,
            preserve_fds=[0, 1, 2, _PROTOCOL_IN, _PROTOCOL_OUT],
        )
    _seccomp.engage(network=network)


def _send(message: _protocol.Message) -> None:
    """Write ``message`` to the protocol channel, whole.

    ``os.write`` may write part of the line, and a half-written line poisons
    the channel, so the rest is written until the line is out.
    """
    view = memoryview(_protocol.encode_message(message))
    while view:
        view = view[os.write(_PROTOCOL_OUT, view) :]


# Whether model code is running. The driver's SIGINT is meant for the call
# it timed out; one the worker receives while it encodes a reply, reads the
# next line, or waits between calls has nothing to interrupt, and raising
# there would lose the reply or the session.
_in_call = False

# Whether a request to the driver is being written. An interrupt then waits
# until the line is out, because half a line would poison the channel.
_sending = False
_interrupt_pending = False

# The protocol channel's read side, opened once ``main`` starts, and the
# process that opened it. A child the code forks shares the channel too.
_calls = None
_channel_pid = None

_request_ids = itertools.count(1)


def _on_interrupt(signum: int, frame: object) -> None:
    global _interrupt_pending
    if _sending:
        _interrupt_pending = True
    elif _in_call:
        raise KeyboardInterrupt


def _host_request(method, arguments=None):
    """Ask the driver to run ``method`` on the host, and return its answer.

    Seeded into the session as ``_commons_request``. The call that asks
    waits here for the driver's reply. The driver sends only replies while
    a call is in flight, and a reply to an earlier request, which an
    interrupt abandoned, is skipped.

    Only the code a call runs may ask, on the worker's main thread: any
    other reader of the channel would take lines meant for the main loop.
    """
    global _sending, _interrupt_pending
    if _calls is None or os.getpid() != _channel_pid:
        raise RuntimeError("the host cannot be reached")
    if not _in_call or threading.current_thread() is not threading.main_thread():
        raise RuntimeError(
            "the host can be reached only from the code a call runs, on its main thread"
        )
    request_id = f"r{next(_request_ids)}"
    message = _protocol.Request(id=request_id, method=str(method), arguments=arguments)
    _sending, _interrupt_pending = True, False
    try:
        _send(message)
    finally:
        _sending = False
    if _interrupt_pending and _in_call:
        _interrupt_pending = False
        raise KeyboardInterrupt
    while True:
        line = _calls.readline()
        if not line:
            raise RuntimeError("the host closed the channel")
        reply = _protocol.decode_message(line)
        if not isinstance(reply, _protocol.Reply):
            raise RuntimeError("the host sent something other than a reply")  # noqa: TRY004
        if reply.id == request_id:
            break
        # Any other reply answers a request an interrupt abandoned.
    if reply.error:
        raise RuntimeError(reply.error)
    return reply.value


# Seeded into the session namespace at startup. Harvested measure sources
# are reference material, which the model reads back with
# inspect.getsource(). They come without their module's imports and
# globals, and a default argument naming one (``def m(region=DEFAULT)``)
# would otherwise fail the define, where R's lazy defaults define fine.
# Each default expression is therefore evaluated behind a guard, and one
# that fails becomes a placeholder naming the expression's source. A call
# that uses the default gets a NameError from the placeholder, never a
# value computed from it.
_DEFINE_SOURCE = '''
import ast as _ast
import itertools as _itertools
import linecache as _linecache


class _CommonsMissing:
    """Stand-in for a default that could not be evaluated in this session."""

    def __init__(self, what):
        self._what = what

    def __repr__(self):
        return f"<{self._what}: could not be evaluated in this session>"

    def _refuse(self, *args, **kwargs):
        raise NameError(
            f"the default `{self._what}` could not be evaluated in this "
            "session; pass this argument explicitly"
        )

    def __getattr__(self, attr):
        if attr.startswith("__"):
            raise AttributeError(attr)
        self._refuse()

    __call__ = __getitem__ = __iter__ = __len__ = _refuse
    __str__ = __format__ = __bool__ = __eq__ = __ne__ = _refuse
    __lt__ = __le__ = __gt__ = __ge__ = __contains__ = _refuse
    __add__ = __radd__ = __sub__ = __rsub__ = __mul__ = __rmul__ = _refuse
    __truediv__ = __rtruediv__ = __mod__ = __rmod__ = _refuse
    __hash__ = object.__hash__


def _commons_default(thunk, what):
    try:
        return thunk()
    except Exception:
        return _CommonsMissing(what)


def _commons_define_source(source, _files=_itertools.count(1)):
    import __future__

    def guard(default):
        segment = _ast.get_source_segment(source, default) or "default"
        return _ast.Call(
            func=_ast.Name(id="_commons_default", ctx=_ast.Load()),
            args=[
                _ast.Lambda(
                    args=_ast.arguments(
                        posonlyargs=[],
                        args=[],
                        kwonlyargs=[],
                        kw_defaults=[],
                        defaults=[],
                    ),
                    body=default,
                ),
                _ast.Constant(value=segment),
            ],
            keywords=[],
        )

    functions = (_ast.FunctionDef, _ast.AsyncFunctionDef, _ast.Lambda)
    tree = _ast.parse(source)
    # Every function whose defaults are evaluated as the source is defined:
    # a def or lambda reached without entering a function body, which runs
    # only when called. A harvested helper can be a lambda assignment.
    defined = []
    stack = list(tree.body)
    while stack:
        node = stack.pop()
        if isinstance(node, functions):
            defined.append(node)
            stack.extend(node.args.defaults)
            stack.extend(d for d in node.args.kw_defaults if d is not None)
        else:
            stack.extend(_ast.iter_child_nodes(node))
    for node in defined:
        # Each default keeps its slot; only its evaluation is guarded.
        node.args.defaults = [guard(d) for d in node.args.defaults]
        node.args.kw_defaults = [
            guard(d) if d is not None else None for d in node.args.kw_defaults
        ]
    _ast.fix_missing_locations(tree)
    # Lets inspect.getsource() read it back; a None mtime is never evicted.
    filename = f"<measure-source-{next(_files)}>"
    _linecache.cache[filename] = (
        len(source), None, source.splitlines(keepends=True), filename
    )
    code = compile(
        tree,
        filename,
        "exec",
        flags=__future__.annotations.compiler_flag,
        dont_inherit=True,
    )
    exec(code, globals())
'''


def _execute(call: _protocol.Call, namespace: dict) -> _protocol.Message:
    """Run one call in the session namespace and render its reply.

    The figures still open when the code finishes are flushed while the
    call can still be interrupted, because drawing a figure runs model code
    and can take as long as the call itself.
    """
    global _in_call
    namespace.update(call.handles)
    transcript = _repl.Transcript()
    # Looked up before model code runs, which can replace it.
    flush = _plots.flush
    _plots.begin(transcript)
    evaluation = None
    _in_call = True
    try:
        evaluation = _repl.run(
            call.code, namespace, transcript, after=lambda: _guarded(flush)
        )
    except KeyboardInterrupt:
        # The driver's SIGINT broke the call out of its computation. The
        # session and its variables survive; the driver reports the
        # interrupt in its own words.
        evaluation = None
    finally:
        _in_call = False
    # Outside the interruptible window, so a second SIGINT cannot escape
    # here. Figures still open, half-drawn after an interrupt, go with it.
    # Only model code can raise here, a KeyboardInterrupt included, and none
    # of it may end the session.
    try:
        _plots.end()
    except BaseException:  # noqa: BLE001, S110 - a figure left open costs nothing more
        pass
    if evaluation is None:
        return _protocol.Error(id=call.id, message="KeyboardInterrupt")
    output = _guarded(lambda: _segments(evaluation.output)) or ()
    if evaluation.error:
        return _protocol.Error(
            id=call.id,
            message=evaluation.error,
            traceback=evaluation.traceback,
            output=output,
        )
    return _protocol.Result(id=call.id, value=evaluation.value, output=output)


def _guarded(step):
    """``step()``'s result, or ``None`` when model code made it fail."""
    try:
        return step()
    except KeyboardInterrupt:
        raise
    except BaseException:  # noqa: BLE001 - a broken step costs its output only
        return None


def _segments(entries) -> tuple:
    """The transcript's entries as protocol segments, within the driver's limits.

    The transcript stays within these limits on its own. Model code can
    still change it directly, so entries that are not text or a valid plot
    are skipped, and output past ``OUTPUT_LIMIT`` segments or
    ``PLOT_LIMIT`` plots is dropped. Without this, the driver would refuse
    the reply and restart the session.
    """
    segments = []
    plots = 0
    for entry in entries:
        if len(segments) >= _protocol.OUTPUT_LIMIT:
            break
        try:
            kind, body = entry
        except (TypeError, ValueError):
            continue
        if type(kind) is not str:
            continue
        if kind in ("stdout", "stderr") and type(body) is str:
            segments.append(_protocol.Text(stream=kind, text=body))
        elif kind == "item" and plots < _protocol.PLOT_LIMIT and _is_plot(body):
            segments.append(body)
            plots += 1
    return tuple(segments)


def _is_plot(item) -> bool:
    """Whether ``item`` is a plot whose images the driver will accept."""
    if type(item) is not _protocol.Plot:
        return False
    try:
        _protocol.png_size(item.png)
        _protocol.png_size(item.display_png)
    except (TypeError, ValueError):
        return False
    return True


def _call_id(line: bytes) -> str | None:
    """The ``id`` of a call line that failed to decode, if it has one."""
    try:
        body = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if isinstance(body, dict) and body.get("type") == "call":
        call_id = body.get("id")
        if isinstance(call_id, str):
            return call_id
    return None


def main() -> None:
    network, protection = sys.argv[1], sys.argv[2]
    # Read by matplotlib when pyplot first needs a backend, so it must be set
    # before model code can import pyplot.
    os.environ["MPLBACKEND"] = _plots.BACKEND
    # Model code often switches to the Agg backend itself. Its figures still
    # come back at the end of the call, so the warning that Agg cannot show
    # them would only mislead the model.
    warnings.filterwarnings("ignore", message="FigureCanvasAgg is non-interactive")
    _engage_sandbox(network, protection)
    # Installed explicitly, so a worker whose parent ignores SIGINT, as a
    # shell does for a background job, can still be interrupted.
    signal.signal(signal.SIGINT, _on_interrupt)
    # The namespace is the session: the same mapping on every call, so a
    # name one call binds is visible to the next. It is seeded before the
    # ready announcement, while a failure can still reach fd 2.
    namespace: dict = {"__name__": "__main__", "_commons_request": _host_request}
    exec(compile(_DEFINE_SOURCE, "<worker>", "exec"), namespace)  # noqa: S102
    _send(_protocol.Ready())
    _silence_stderr()

    global _calls, _channel_pid
    calls = _calls = os.fdopen(_PROTOCOL_IN, "rb")
    _channel_pid = os.getpid()
    while True:
        line = calls.readline()
        if not line:
            return  # The driver is gone, and with it the reason to be here.
        try:
            message = _protocol.decode_message(line)
        except _protocol.ChannelError:
            return  # No later line can be trusted; the driver starts over.
        except _protocol.ProtocolError as error:
            # One bad line costs the line, not the session. The driver is
            # waiting on the call's reply, so a call it can still key gets
            # its error now rather than a silent wait for the timeout.
            call_id = _call_id(line)
            if call_id is not None:
                message = f"the call could not be decoded: {error}"
                _send(_protocol.Error(id=call_id, message=message))
            continue
        if isinstance(message, _protocol.Reply):
            # A late answer to a request an interrupt abandoned.
            continue
        if not isinstance(message, _protocol.Call):
            # The driver only ever sends calls; anything else means the two
            # sides disagree about the protocol, and the channel is done.
            return
        _send(_execute(message, namespace))


if __name__ == "__main__":
    _PROTOCOL_IN, _PROTOCOL_OUT = _claim_protocol_channel()
    main()
