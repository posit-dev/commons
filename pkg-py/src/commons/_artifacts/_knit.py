"""Knits a document while it is still being written.

"Knitting" means running the code in a document and putting the results in
place beside the text. The name comes from knitr, the R package that does this
for R Markdown and Quarto documents. This package does its own knitting,
in Python.

A document is Quarto Markdown that the model streams in. As it arrives,
`ArtifactRun`:

1. splits it into prose, code cells, and inline expressions (`_segment.py`);
2. runs each cell or expression once its closing backticks arrive, in a
   sandboxed session that belongs to the document, which asks the app for
   data (`_commons.py`);
3. turns the prose and results into HTML (`_html.py`) and sends the view what
   changed.

The saved source stays a Quarto document, but the view is not made with
`quarto render`, which needs the whole document and takes seconds to start.

This supports a subset of Quarto on purpose: prose, tables, code cells that
start at the left margin, inline expressions, and callouts. Other syntax, such
as math, citations, cross-references, and shortcodes, shows as plain text. The
only cell option read is `label`. Each block of prose is rendered on its own,
so a footnote works only when its text is in the same block. The artifacts
skill in prompts/skills/ tells the model what it can use.

pkg-r/R/artifact-knit.R does the same for R documents. The shared cases in
tests/shared/artifact-segment.json and artifact-render.json pin what both
must agree on.
"""

from __future__ import annotations

import collections
import concurrent.futures
import html
import threading
import weakref
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from .._execution._backend import Network
from .._execution._driver import Failure, Worker
from .._execution._protocol import Error, Result
from .._execution._thread import WorkerThread
from ._commons import KNIT_INIT, Resolve, ask_host
from ._document import (
    ArtifactInvalid,
    split_artifact_source,
    validate_artifact_frontmatter,
)
from ._html import (
    _cell_markdown,
    _inline_text,
    artifact_error_html,
    artifact_error_inline,
    artifact_header_html,
    artifact_pending_html,
    convert_divs,
    markdown_fragment_html,
    merge_code_folds,
)
from ._segment import (
    _attach_units,
    _substitute_inline,
    artifact_units,
    cell_code,
    segment_artifact_body,
    unclosed_cell,
)

__all__ = ["ArtifactRun", "KnitOutcome"]

# The engine whose cells run here. Cells in any other engine show an error.
ENGINE = "python"

PENDING_INLINE = '<span class="commons-pending">…</span>'


@dataclass(frozen=True)
class KnitOutcome:
    """How a run went: each piece's HTML, and the errors to report to the model.

    ``write_error`` says why the version's files could not be written, which
    the model cannot fix, so it is kept apart from the document's errors.
    """

    html: list[str]
    errors: list[str] = field(default_factory=list)
    write_error: str = ""


Notify = Callable[[dict[str, Any]], None]


class ArtifactRun:
    """Knits one version of a document in its own sandboxed session.

    Outputs are kept per code unit, a cell or an inline expression in
    document order. When a unit's text changes, it runs again, and so does
    every unit after it, since they may read what it defined.
    ``notify`` receives the view's updates: ``pieces`` with the HTML of the
    pieces that changed, and ``status`` while the run waits on its code. It
    is called with the run's lock held, from the caller's thread or the
    session's, so it must hand the update on without blocking.
    ``shown`` says whether this run is the one the view shows; a run
    superseded by a newer version keeps going, so its edit can report how
    it went, but stops updating the view. ``resolve`` answers the document's
    ``commons`` calls on the host, from a worker thread.
    """

    def __init__(
        self,
        artifact_id: str,
        title: str,
        *,
        resolve: Resolve,
        notify: Notify,
        shown: Callable[[], bool] = lambda: True,
        network: Network = "none",
        worker: Callable[..., Worker] = Worker,
    ) -> None:
        self.artifact_id = artifact_id
        self.title = title
        self._resolve = resolve
        self._notify = notify
        self._shown = shown
        self._network: Network = network
        self._make_worker = worker
        self._lock = threading.RLock()
        self._thread: WorkerThread | None = None
        # The sessions that have the document's `commons`. A session that
        # restarts mid-run is a new worker, so it is defined again.
        self._initialized: weakref.WeakSet[Worker] = weakref.WeakSet()
        # Units waiting to run, in order, each with the unit it was queued
        # as; one whose unit has since changed is skipped.
        self._pending: collections.deque[tuple[int, dict[str, Any]]] = (
            collections.deque()
        )
        self._running = False
        self._pumping = False
        self._idle: list[Callable[[], None]] = []
        self._unclosed: str | None = None
        self._front: dict[str, Any] | None = None
        self._front_error: str | None = None
        self._units: list[dict[str, Any]] = []
        self._pieces: list[dict[str, Any]] = []
        self._sent: list[str] = []
        self._cache: dict[str, str] = {}
        # Set once the whole source has arrived.
        self._complete = False
        self.cancelled = False

    # ---- driving the run ---------------------------------------------------

    def update(self, source: str, complete: bool = False) -> None:
        """Bring the run up to date with the source received so far.

        Validates the frontmatter once it closes, queues every newly complete
        code unit, and sends the pieces whose HTML changed. A partial update
        that arrives after the complete source is ignored.
        """
        with self._lock:
            if self.cancelled or (self._complete and not complete):
                return
            self._complete = complete
            if self._front is None and self._front_error is None:
                split = split_artifact_source(source, complete=complete)
                if split is None:
                    if complete:
                        self._front_error = (
                            "The frontmatter that opens the document needs a "
                            "closing `---` line."
                        )
                        self._status("failed", self._front_error)
                    return
                try:
                    self._front = validate_artifact_frontmatter(split[0])
                except ArtifactInvalid as exc:
                    self._front_error = str(exc)
                    self._status("failed", self._front_error)
                    return
            if self._front_error is not None:
                return
            split = split_artifact_source(source, complete=complete)
            body = split[1] if split is not None else ""
            pieces = segment_artifact_body(body, complete=complete)
            units = artifact_units(pieces)
            changed = False
            for i, unit in enumerate(units):
                if i >= len(self._units):
                    self._units.append({**unit, "status": "pending"})
                elif changed or self._units[i]["text"] != unit["text"]:
                    changed = True
                    self._units[i] = {**unit, "status": "pending"}
                else:
                    continue
                self._pending.append((i, self._units[i]))
            if complete:
                ordinal = unclosed_cell(pieces)
                self._unclosed = (
                    None
                    if ordinal is None
                    else f"Cell {ordinal} has no closing fence, so it did not run."
                )
            self._pieces = _attach_units(pieces, units)
            self._emit()
        self._pump()

    def finish(self, source: str) -> concurrent.futures.Future[KnitOutcome]:
        """Settle once every queued unit has run, with the run's outcome."""
        outcome: concurrent.futures.Future[KnitOutcome] = concurrent.futures.Future()
        self.update(source, complete=True)
        with self._lock:
            if self._front_error is not None:
                self.close()
                outcome.set_result(KnitOutcome(html=[], errors=[self._front_error]))
                return outcome
            if any(u["status"] == "pending" for u in self._units):
                self._status("running")

            def settle() -> None:
                self.close(wait=False)
                with self._lock:
                    self._emit()
                    result = KnitOutcome(html=list(self._sent), errors=self._errors())
                # Outside the lock: the store's callbacks take its own lock, which
                # is held while it reads this run.
                outcome.set_result(result)

            idle = not self._running and not self._pending
            if not idle:
                self._idle.append(settle)
        if idle:
            settle()
        return outcome

    def adopt(self, units: Sequence[dict[str, Any]]) -> None:
        """Start from an earlier run's finished units, whose code is unchanged."""
        with self._lock:
            self._units = [dict(unit) for unit in units]

    def units(self) -> list[dict[str, Any]]:
        """The code units and how each one ran."""
        with self._lock:
            return [dict(unit) for unit in self._units]

    def html(self) -> list[str]:
        """Each piece's HTML as last sent to the view."""
        return list(self._sent)

    @property
    def heading(self) -> str:
        """The document's title: its frontmatter's, or else its tag's."""
        with self._lock:
            return str((self._front or {}).get("title") or self.title)

    @property
    def front_error(self) -> str | None:
        """Why the frontmatter was refused, or None."""
        with self._lock:
            return self._front_error

    @property
    def sending(self) -> threading.RLock:
        """Held while the run sends pieces, so a copy of them sent meanwhile stays current."""
        return self._lock

    def stop(self) -> None:
        """Stop the code still running or waiting, which becomes an error in place.

        Unlike ``cancel()``, the run still settles, with what it has.
        """
        with self._lock:
            waiting = list(self._pending)
            self._pending.clear()
            for i, unit in waiting:
                self._apply(i, unit, _unit_stopped())
        # Closing the session cancels the code it is running.
        self.close(wait=False)

    def cancel(self, wait: bool = True) -> None:
        """Abandon the run. ``wait=False`` lets its session close in the background."""
        with self._lock:
            self.cancelled = True
        self.close(wait)

    def close(self, wait: bool = True) -> None:
        """Close the document's session. A later unit starts a fresh one."""
        with self._lock:
            thread, self._thread = self._thread, None
        if thread is not None:
            thread.close(wait)

    # ---- running units -----------------------------------------------------

    def _pump(self) -> None:
        """Start the next waiting unit unless one is running, one at a time.

        A unit that finishes calls this again, so the units run in order.
        Only one thread starts units at a time; a unit that finishes while
        another thread is starting units leaves the next start to it.
        """
        with self._lock:
            if self._pumping:
                return
            self._pumping = True
        while True:
            idle: list[Callable[[], None]] = []
            with self._lock:
                started = self._start_next()
                if started is None:
                    self._pumping = False
                    if not self._running and not self._pending:
                        idle, self._idle = self._idle, []
            if started is None:
                for settle in idle:
                    settle()
                return
            future, i, unit = started
            future.add_done_callback(
                lambda done, i=i, unit=unit: self._finished(i, unit, done)
            )

    def _start_next(
        self,
    ) -> tuple[concurrent.futures.Future[dict[str, Any]], int, dict[str, Any]] | None:
        """Schedule the next unit still current, or ``None``. Needs the lock."""
        while not self._running and self._pending:
            i, unit = self._pending.popleft()
            if self.cancelled or self._units[i] is not unit:
                continue
            future = self._ensure_thread().schedule(
                lambda worker, unit=unit: self._run_unit(worker, unit)
            )
            if future is None:
                self._apply(i, unit, _unit_failure("the document's session is closed."))
                continue
            self._running = True
            return future, i, unit
        return None

    def _finished(
        self,
        i: int,
        unit: dict[str, Any],
        done: concurrent.futures.Future[dict[str, Any]],
    ) -> None:
        result = self._settle(done)
        with self._lock:
            if result is not None:
                self._apply(i, unit, result)
            self._running = False
        self._pump()

    def _apply(self, i: int, unit: dict[str, Any], result: dict[str, Any]) -> None:
        """Record unit ``i``'s result, unless it changed while it ran. Needs the lock."""
        if self._units[i] is unit:
            self._units[i] = {**unit, **result}
            self._emit()

    def _settle(
        self, done: concurrent.futures.Future[dict[str, Any]]
    ) -> dict[str, Any] | None:
        """A finished unit's result, closing the session when it was lost."""
        if done.cancelled():
            return None if self.cancelled else _unit_stopped()
        exc = done.exception()
        if exc is not None:
            self.close()
            return _unit_failure(str(exc) or type(exc).__name__)
        result = done.result()
        if result.pop("lost", False):
            # Later units start a fresh session.
            self.close()
        return result

    def _ensure_thread(self) -> WorkerThread:
        if self._thread is None:

            async def on_request(method: str, arguments: Any) -> Any:
                return await ask_host(self._resolve, method, arguments)

            self._thread = WorkerThread(
                self._make_worker(network=self._network, on_request=on_request)
            )
        return self._thread

    async def _run_unit(self, worker: Worker, unit: dict[str, Any]) -> dict[str, Any]:
        if unit["kind"] == "cell" and unit["engine"] != ENGINE:
            message = f"Only Python cells run, not `{unit['engine']}`."
            return {
                "status": "error",
                "error": message,
                "html": artifact_error_html(message),
            }
        if worker not in self._initialized:
            init = await worker.run(KNIT_INIT)
            if not isinstance(init, Result):
                return {**_unit_failure(_failure_text(init)), "lost": True}
            self._initialized.add(worker)
        # Python reads leading spaces as an indent, which `{python}  x` has.
        code = (
            cell_code(unit["text"]) if unit["kind"] == "cell" else unit["text"].strip()
        )
        reply = await worker.run(code)
        if isinstance(reply, Failure):
            return {**_unit_failure(reply.message), "lost": not reply.kept_session}
        error = reply.message if isinstance(reply, Error) else None
        status = "done" if error is None else "error"
        if unit["kind"] == "inline":
            value = (
                html.escape(_inline_text(reply.value))
                if isinstance(reply, Result)
                else artifact_error_inline(reply.message)
            )
            return {"status": status, "error": error, "value": value}
        html_text = markdown_fragment_html(_cell_markdown(code, reply))
        return {"status": status, "error": error, "html": html_text}

    # ---- the view ----------------------------------------------------------

    def _errors(self) -> list[str]:
        errors = []
        for unit in self._units:
            if unit["status"] != "error":
                continue
            if unit["kind"] == "cell":
                where = f"Cell {unit['ordinal']}"
                if unit.get("label"):
                    where += f" (`{unit['label']}`)"
            else:
                where = f"Inline `{{python}} {unit['text']}`"
            errors.append(f"{where}: {unit['error']}")
        if self._unclosed is not None:
            errors.append(self._unclosed)
        return errors

    def _status(self, status: str, error: str | None = None) -> None:
        if self.cancelled or not self._shown():
            return
        self._notify(
            {"type": "status", "id": self.artifact_id, "status": status, "error": error}
        )

    def _emit(self) -> None:
        """Send only the pieces whose HTML changed since the last call."""
        if self.cancelled:
            return
        front = dict(self._front or {})
        front.setdefault("title", self.title)
        # The cache keeps only what this render used, so a block that grew
        # chunk by chunk leaves no trail of its earlier renderings.
        used: dict[str, str] = {}
        rendered = artifact_header_html(front) + merge_code_folds(
            [self._piece_html(piece, used) for piece in self._pieces]
        )
        self._cache = used
        old = self._sent
        changed = [
            i for i, text in enumerate(rendered) if i >= len(old) or old[i] != text
        ]
        shrunk = len(rendered) < len(old)
        self._sent = rendered
        if (changed or shrunk) and self._shown():
            self._notify(
                {
                    "type": "pieces",
                    "id": self.artifact_id,
                    "pieces": [{"index": i, "html": rendered[i]} for i in changed],
                    "count": len(rendered),
                }
            )

    def _piece_html(self, piece: dict[str, Any], used: dict[str, str]) -> str:
        if piece["kind"] == "cell":
            index = piece.get("unit")
            if index is None:
                if self._unclosed is not None:
                    return artifact_error_html(self._unclosed)
                return artifact_pending_html("Writing code…")
            unit = self._units[index]
            if unit["status"] == "pending":
                return artifact_pending_html("Running…")
            return unit["html"]
        values = []
        for i in piece["units"]:
            unit = self._units[i] if i < len(self._units) else None
            values.append(
                PENDING_INLINE
                if unit is None or unit["status"] == "pending"
                else unit["value"]
            )
        text = _substitute_inline(piece["text"], values)
        cached = used.get(text) or self._cache.get(text)
        if cached is None:
            cached = markdown_fragment_html(convert_divs(text))
        used[text] = cached
        return cached


def _unit_failure(message: str) -> dict[str, Any]:
    return {
        "status": "error",
        "error": message,
        "html": artifact_error_html(message),
        "value": artifact_error_inline(message),
    }


def _unit_stopped() -> dict[str, Any]:
    """The result of code that was stopped, so it must run before it is reused."""
    return {**_unit_failure("the run was stopped."), "stopped": True}


def _failure_text(reply: Result | Error | Failure) -> str:
    if isinstance(reply, Error):
        return reply.message
    if isinstance(reply, Failure):
        return reply.message
    return "the document's session could not start."
