"""The worker's lifecycle: lazy spawn, one call at a time, timeouts, and the idle reap.

A ``Worker`` owns one persistent Python session, started through an
``ExecBackend``. No process exists until the first call; one that sits idle
is closed, and the next call starts a fresh one. Calls are serialized
through an ``asyncio.Lock``, because the single session can only run one
piece of code at a time. A call that outruns its time limit, or whose
caller cancels it, is interrupted first and restarted only if the
interrupt goes unanswered. An interrupted session keeps its variables; a
restarted one will lose them.

The R package runs the same lifecycle in pkg-r/R/run-r.R
(``worker_ensure()``, ``run_r_tool()``, ``worker_await()``, and
``schedule_worker_reap()``), on a callr session driven through promises.
"""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Self

from .._handles import HandleStore
from . import _protocol
from ._backend import ExecBackend, LocalBackend, Network, WorkerSession
from ._protocol import Call, Error, Ready, Reply, Request, Result

__all__ = ["Failure", "RequestHandler", "Worker"]

# Answers a call's request to the host: the method it named and the
# arguments it sent. A raised exception's message is sent back as the error.
RequestHandler = Callable[[str, Any], Awaitable[Any]]

CALL_TIMEOUT = 60.0
IDLE_TIMEOUT = 600.0

# How long an interrupted worker gets to answer before it is restarted.
INTERRUPT_GRACE = 5.0

# Startup is interpreter boot plus the sandbox engage; a start that
# never finishes should fail the call rather than hang.
SPAWN_TIMEOUT = 30.0

# The most time the host may spend, in all, answering one call's requests.
HOST_TIMEOUT = 120.0


@dataclass(frozen=True, kw_only=True)
class Failure:
    """A call that never got an answer from the worker.

    ``message`` is written for the model and says whether the session
    survived: an interrupted session kept its variables, a restarted one
    lost them, and the difference decides what the model should retry.
    ``kept_session`` says the same for code that acts on it.
    """

    message: str
    kept_session: bool = False


class Worker:
    """One persistent Python session in a sandboxed worker.

    Construction defers startup to the first ``run()`` call.
    ``measure_sources`` are the trusted measures as source text.
    The worker is a fresh interpreter and shares no objects with this process,
    so each start execs ``measure_sources`` to install the definitions
    into the worker. ``backend`` decides where the worker runs; the default
    ``LocalBackend`` decides its protection at construction, so a host
    commons cannot protect fails here, ahead of any model asking to run code.

    ``on_request`` answers the requests a running call sends to the host
    through the session's ``_commons_request``. Without it, every request
    is answered with an error. The host's answers to one call may take
    ``host_timeout`` seconds in all; a request past that is answered with
    an error.
    """

    def __init__(
        self,
        *,
        network: Network = "none",
        measure_sources: Sequence[str] = (),
        backend: ExecBackend | None = None,
        call_timeout: float = CALL_TIMEOUT,
        idle_timeout: float = IDLE_TIMEOUT,
        interrupt_grace: float = INTERRUPT_GRACE,
        spawn_timeout: float = SPAWN_TIMEOUT,
        host_timeout: float = HOST_TIMEOUT,
        on_request: RequestHandler | None = None,
    ) -> None:
        if network not in ("none", "full"):
            raise ValueError(f"unknown network access level {network!r}")
        self._backend = backend if backend is not None else LocalBackend()
        self._network: Network = network
        self._closed = False
        self._measure_sources = list(measure_sources)
        self._call_timeout = call_timeout
        self._idle_timeout = idle_timeout
        self._interrupt_grace = interrupt_grace
        self._spawn_timeout = spawn_timeout
        self._host_timeout = host_timeout
        self._on_request = on_request

        self._session: WorkerSession | None = None
        # How many of the store's handles the running worker has, and which
        # store they came from; a different store is synced from its start.
        self._synced = 0
        self._synced_store: HandleStore | None = None
        self._pending = 0
        self._reap_task: asyncio.Task[None] | None = None
        # A close outlives a cancelled aclose(), so it needs an owner that
        # keeps it from being garbage-collected.
        self._closing: asyncio.Task[None] | None = None
        self._last_used = 0.0
        self._lock = asyncio.Lock()
        self._ids = itertools.count(1)
        # Set when a cancelled call shut the session down; take_restart()
        # reports it once, so the model learns its variables were reset.
        self._restarted = False
        # The id of the message whose reply is being read, so a cancelled
        # call knows which reply to wait for before keeping the session.
        self._awaiting: str | None = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def run(
        self, code: str, handles: HandleStore | None = None
    ) -> Result | Error | Failure:
        """Run ``code`` in the session and report what came back.

        A ``Result`` is the code's answer, an ``Error`` is the code's own
        exception, and a ``Failure`` is the machinery's: the worker timed
        out, crashed, or would not start. ``handles`` is the conversation's
        result store; entries the worker has not seen yet are sent ahead
        of the call, so a restarted worker is re-synced from the store's
        beginning.

        The pending count is incremented before the call queues on the
        lock and decremented exactly once when it settles, however it
        settles, so the reaper can never close the worker beneath a call
        in flight.
        """
        if self._closed:
            return Failure(message="the Python session is closed.")
        self._pending += 1
        try:
            async with self._lock:
                # A call queued behind aclose() must not start a worker that
                # the close would then have to kill.
                if self._closed:
                    return Failure(message="the Python session is closed.")
                return await self._call(code, handles)
        finally:
            self._pending -= 1
            self._schedule_reap()

    def take_restart(self) -> bool:
        """Whether a cancelled call restarted the session since the last ask.

        Only a call whose cancel ended in a restart counts. One cancelled
        while it waited for the lock, or one the interrupt stopped, left the
        session and its variables in place.
        """
        restarted, self._restarted = self._restarted, False
        return restarted

    async def aclose(self) -> None:
        """Close the worker, cancelling the idle reap.

        The close waits to acquire the lock until any running call, and
        any start under way, releases it; after the close acquires the
        lock, no worker starts. The close runs in its own task, so
        cancelling ``aclose()`` while it waits out a running call still
        closes the worker, and the caller still receives the
        ``CancelledError``. The close waits for the backend's shutdowns,
        the reaper's included, last.
        """
        self._closed = True
        if self._reap_task is not None:
            self._reap_task.cancel()
            self._reap_task = None
        if self._closing is None:
            self._closing = asyncio.ensure_future(self._close_locked())
        await asyncio.shield(self._closing)

    async def _close_locked(self) -> None:
        """The close proper, serialized against any call still in flight."""
        async with self._lock:
            await self._shutdown()
        await self._backend.aclose()

    async def _call(
        self, code: str, handles: HandleStore | None
    ) -> Result | Error | Failure:
        """One call, run under the lock with the worker up."""
        self._awaiting = None
        try:
            session = await self._ensure()
            if handles is not None:
                failure = await self._sync(session, handles)
                if failure is not None:
                    return failure
            call_id = f"c{next(self._ids)}"
            await self._send(session, Call(id=call_id, code=code))
            self._awaiting = call_id
            return await self._await_reply(session, call_id)
        except _protocol.ProtocolError as exc:
            # The call did not fit the channel, and was refused before any
            # of it was written, so the worker is still in step.
            return Failure(
                message=f"the code could not be sent: {exc}. The session and "
                "its variables remain available.",
                kept_session=True,
            )
        except TimeoutError:
            # The write blocked: the worker stopped reading, and a caller
            # waiting on a pipe has no timeout of its own. This one is the
            # call's.
            await self._shutdown()
            return Failure(
                message="the Python session stopped reading its calls, so it "
                "was restarted. Session variables were reset."
            )
        except ConnectionError:
            # The worker exited between calls without its exit being seen
            # yet, so the write found no reader.
            await self._shutdown()
            return Failure(
                message="the Python session exited and was restarted. "
                "Session variables were reset."
            )
        except asyncio.CancelledError:
            # The caller gave up mid-call, but the worker has not: it is
            # still running the code, or about to answer into a channel the
            # next call would misread as its own reply. Interrupt it and
            # read that reply before releasing the lock; shut it down if no
            # reply comes, or if the cancel left the channel out of step.
            awaiting, self._awaiting = self._awaiting, None
            session = self._session
            kept = False
            if awaiting is not None and session is not None:
                try:
                    kept = await self._interrupt_for(session, awaiting)
                except asyncio.CancelledError:
                    # Cancelled again while waiting: stop waiting.
                    kept = False
            if not kept:
                self._restarted = True
                await self._shutdown()
            raise
        except Exception as exc:  # noqa: BLE001 - any start or write failure fails the call
            # A start or write failure leaves the worker's state unknown;
            # start over rather than trust it.
            await self._shutdown()
            return Failure(message=str(exc))

    async def _sync(
        self, session: WorkerSession, handles: HandleStore
    ) -> Failure | None:
        """Send the store's handles the worker does not have, one message each.

        A restarted worker is sent the whole store again, and in a single
        message a large store would outgrow the channel and be shrunk to
        reprs. Each handle counts as synced once the worker acknowledges
        it; one the worker could not decode is skipped rather than retried
        on every call.
        """
        if handles is not self._synced_store:
            self._synced_store, self._synced = handles, 0
        for id_ in handles.ids()[self._synced :]:
            sync_id = f"s{next(self._ids)}"
            try:
                await self._send(
                    session,
                    Call(id=sync_id, code="None", handles={id_: handles.get(id_)}),
                )
            except _protocol.ProtocolError:
                # Refused before any of it was written; a handle that cannot
                # fit the channel never will, so it is skipped.
                self._synced += 1
                continue
            self._awaiting = sync_id
            try:
                reply = await asyncio.wait_for(
                    _protocol.read_message(session.stdout), self._call_timeout
                )
            except TimeoutError:
                await self._shutdown()
                return Failure(
                    message="the Python session stopped answering, so it was "
                    "restarted. Session variables were reset."
                )
            except (_protocol.ProtocolError, _protocol.ChannelError) as exc:
                await self._shutdown()
                return _unparseable(exc)
            outcome = await self._classify(sync_id, reply)
            if isinstance(outcome, Failure):
                return outcome
            self._synced += 1
        return None

    async def _send(self, session: WorkerSession, message: Call | Reply) -> None:
        """Write ``message``, giving up on a worker that stops reading.

        A worker that never reads its stdin would otherwise block the
        writer in ``drain()`` forever, and no call timeout would ever
        start.
        """
        # Until the write completes, there is no reply to wait for.
        self._awaiting = None
        await asyncio.wait_for(
            _protocol.write_message(session.stdin, message), self._call_timeout
        )

    async def _await_reply(
        self, session: WorkerSession, call_id: str
    ) -> Result | Error | Failure:
        """Wait for the in-flight call's reply, with the timeout and escalation.

        Requests the call sends to the host are answered as they come. The
        time limit covers the call's own running time, so the time the host
        spends answering is added back to it, up to the host's own limit.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._call_timeout
        host_left = self._host_timeout
        while True:
            try:
                reply = await asyncio.wait_for(
                    _protocol.read_message(session.stdout),
                    max(0.0, deadline - loop.time()),
                )
            except TimeoutError:
                return await self._escalate(session, call_id)
            except (_protocol.ProtocolError, _protocol.ChannelError) as exc:
                await self._shutdown()
                return _unparseable(exc)
            if not isinstance(reply, Request):
                return await self._classify(call_id, reply)
            answering = loop.time()
            await self._answer(session, reply, host_left)
            spent = loop.time() - answering
            # Time past the host's limit, such as sending a large answer,
            # counts against the call.
            deadline += min(spent, max(0.0, host_left))
            host_left -= spent
            self._awaiting = call_id

    async def _answer(
        self, session: WorkerSession, request: Request, budget: float
    ) -> None:
        """Run ``request`` on the host within ``budget`` seconds, and send the reply."""
        exhausted = (
            f"the host took more than {self._host_timeout:g} "
            "seconds in all to answer this code's requests."
        )
        if self._on_request is None:
            answer = Reply(id=request.id, error="this session cannot reach the host.")
        elif budget <= 0:
            # Spent already, so the handler never starts a query.
            answer = Reply(id=request.id, error=exhausted)
        else:
            limit = asyncio.timeout(budget)
            try:
                async with limit:
                    value = await self._on_request(request.method, request.arguments)
                answer = Reply(id=request.id, value=value)
            except Exception as exc:  # noqa: BLE001 - the call reports it
                if isinstance(exc, TimeoutError) and limit.expired():
                    message = exhausted
                else:
                    message = str(exc) or type(exc).__name__
                answer = Reply(id=request.id, error=message)
        try:
            await self._send(session, answer)
        except _protocol.ProtocolError as exc:
            await self._send(
                session,
                Reply(id=request.id, error=f"the answer could not be sent: {exc}"),
            )

    async def _read_past_requests(
        self, session: WorkerSession, timeout: float
    ) -> _protocol.Message | None:
        """The worker's next message that is not a request, within ``timeout``.

        Used while an interrupt is pending: a request sent before the
        interrupt is left unanswered, because the interrupt ends the wait
        for its reply, and a late reply would be read as the next call.
        """

        async def read() -> _protocol.Message | None:
            while True:
                message = await _protocol.read_message(session.stdout)
                if not isinstance(message, Request):
                    return message

        return await asyncio.wait_for(read(), timeout)

    async def _classify(
        self, call_id: str, reply: _protocol.Message | None
    ) -> Result | Error | Failure:
        """Map a reply, or the channel's end, onto the call's outcome."""
        if reply is None:
            await self._shutdown()
            return Failure(
                message="the Python session crashed and was restarted. "
                "Session variables were reset."
            )
        if not isinstance(reply, (Result, Error)) or reply.id != call_id:
            # The one-in-flight contract is what keys a reply to its call; a
            # reply outside it means the two sides disagree, and the worker
            # cannot be trusted to stay in step.
            await self._shutdown()
            return Failure(
                message="the Python session answered out of turn, so it was "
                "restarted. Session variables were reset."
            )
        return reply

    async def _interrupt_for(self, session: WorkerSession, message_id: str) -> bool:
        """Interrupt the worker and read the reply to ``message_id``.

        Returns whether the reply came within the grace window, which
        proves the session is alive and in step. The reply itself is
        discarded: the caller that wanted it has gone. A worker that is
        already idle ignores the interrupt.
        """
        session.interrupt()
        try:
            reply = await self._read_past_requests(session, self._interrupt_grace)
        except (TimeoutError, _protocol.ProtocolError, _protocol.ChannelError):
            return False
        return isinstance(reply, (Result, Error)) and reply.id == message_id

    async def _escalate(self, session: WorkerSession, call_id: str) -> Failure:
        """Interrupt the in-flight call; restart the worker if it stays silent.

        The interrupt raises KeyboardInterrupt inside the worker's call,
        which breaks it out of the computation and leaves the session alive.
        A worker that answers within the grace window was interrupted; if
        the worker does not respond, it is hard-restarted instead.

        The grace-window reply must meet the same contract as any other:
        only this call's own ``Result`` or ``Error`` proves the session
        survived.
        """
        session.interrupt()
        try:
            reply = await self._read_past_requests(session, self._interrupt_grace)
        except TimeoutError:
            await self._shutdown()
            return Failure(
                message=f"the code exceeded the {self._call_timeout:g}-second "
                "time limit and the Python session did not respond to an "
                "interrupt, so it was restarted. Session variables were reset."
            )
        except (_protocol.ProtocolError, _protocol.ChannelError) as exc:
            await self._shutdown()
            return _unparseable(exc)
        outcome = await self._classify(call_id, reply)
        if isinstance(outcome, Failure):
            return outcome
        # The reply itself is discarded: whatever the call was doing when
        # it was interrupted, the answer the model needs is that its code
        # ran out of time.
        return Failure(
            message=f"the code was interrupted after exceeding the "
            f"{self._call_timeout:g}-second time limit. The session and its "
            "variables remain available.",
            kept_session=True,
        )

    async def _ensure(self) -> WorkerSession:
        """Start the worker if none is running, and define its measure sources."""
        if self._session is not None and self._session.returncode is None:
            return self._session
        # A worker that died between calls is still attached here; close it
        # before replacing it, so its files go with it.
        await self._shutdown()
        try:
            session = await self._backend.start(network=self._network)
        except OSError as exc:
            raise RuntimeError(f"the Python session failed to start: {exc}") from exc
        self._session = session
        self._synced = 0
        try:
            ready = await asyncio.wait_for(
                _protocol.read_message(session.stdout), self._spawn_timeout
            )
            if not isinstance(ready, Ready):
                # A dead or protocol-breaking worker, not a bad argument.
                raise RuntimeError(  # noqa: TRY004
                    "the worker exited before it was ready"
                )
            for index, source in enumerate(self._measure_sources):
                await self._define(session, index, source)
        except TimeoutError:
            await self._shutdown()
            detail = await session.stderr()
            raise RuntimeError(
                "the Python session failed to start: the worker stopped "
                "responding during startup"
                + (f"\n{detail}" if detail else "")
            ) from None
        except Exception as exc:
            await self._shutdown()
            # A worker that wrote its failure just before exiting may have
            # bytes still in the pipe; the session's stderr waits for them.
            detail = await session.stderr()
            raise RuntimeError(
                f"the Python session failed to start: {exc}"
                + (f"\n{detail}" if detail else "")
            ) from exc
        return session

    async def _define(self, session: WorkerSession, index: int, source: str) -> None:
        """Define one measure source in a freshly started worker.

        A source that raises an error is skipped, so one bad harvest cannot fail
        every start. Only a worker that stops answering fails the start.

        ``_commons_define_source`` is seeded into every worker's session at
        startup: it compiles with annotations deferred and replaces each
        default whose evaluation raises an ``Exception`` with a placeholder,
        because a harvested source's own module imports and globals do not exist
        in the session.
        """
        payload = f"_commons_define_source({source!r})"
        await asyncio.wait_for(
            _protocol.write_message(
                session.stdin, Call(id=f"init-{index}", code=payload)
            ),
            self._spawn_timeout,
        )
        reply = await asyncio.wait_for(
            _protocol.read_message(session.stdout), self._spawn_timeout
        )
        if isinstance(reply, Error):
            # The source's own failure: the session lacks only that
            # definition, and a call that uses it gets a NameError.
            return
        if not isinstance(reply, Result):
            raise RuntimeError(  # noqa: TRY004 - a failed start, not a bad argument
                "the worker exited while defining measure sources"
            )

    def _schedule_reap(self) -> None:
        """Close the worker after a quiet stretch; the next call restarts it.

        One timer per worker, re-armed as each call settles: the reaper
        fires only when nothing has used the worker for the whole idle
        window and no call is in flight. A closed worker gets no timer: a
        call settling as ``aclose()`` runs must not leave one running.
        """
        if self._closed:
            return
        self._last_used = asyncio.get_running_loop().time()
        if self._reap_task is not None:
            self._reap_task.cancel()
        self._reap_task = asyncio.ensure_future(self._reap_when_idle())

    async def _reap_when_idle(self) -> None:
        try:
            await asyncio.sleep(self._idle_timeout + 1)
        except asyncio.CancelledError:
            return
        quiet = asyncio.get_running_loop().time() - self._last_used
        if self._pending == 0 and quiet >= self._idle_timeout:
            await self._shutdown()

    async def _shutdown(self) -> None:
        """Close the worker, if any, and forget its state.

        The state is cleared before the close is awaited, so a call that
        starts while the kill is still in flight starts a fresh worker
        rather than queue behind a dying one. The backend finishes the
        close even if this caller is cancelled while it waits.
        """
        session, self._session = self._session, None
        self._synced = 0
        if session is not None:
            await session.close()


def _unparseable(exc: Exception) -> Failure:
    return Failure(
        message="the Python session answered with a line that does not "
        f"parse ({exc}), so it was restarted. Session variables were reset."
    )
