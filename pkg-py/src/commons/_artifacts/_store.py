"""The documents a conversation writes, their versions, and the edit_artifact tool.

The agent writes a document inside a `<artifact>` tag (see
`CitationScanner`) and changes it with `edit_artifact`. Each saved version is
written to its own directory as ordinary Quarto source a user could deploy
as it stands, next to the HTML the knitted view became. pkg-r/R/artifacts.R
keeps R's documents under the same contract.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import dataclasses
import html
import logging
import re
import shutil
import tempfile
import threading
import time
import warnings
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from chatlas import ContentToolResult, Tool
from chatlas.types import ContentText

from .._citation_scan import CitationScanner, is_artifact_id
from .._citations import tool_result
from .._execution._backend import Network
from .._reminders import ContentTurnReminder
from ._document import ArtifactInvalid, apply_artifact_edit, parse_artifact_document
from ._html import artifact_document_html
from ._knit import ArtifactRun, KnitOutcome
from ._segment import artifact_units, segment_artifact_body

__all__ = [
    "ARTIFACT_FOLLOWUP_LIMIT",
    "ArtifactStore",
    "edit_artifact_tools",
    "turns_artifact_values",
]

logger = logging.getLogger(__name__)

# How many hidden turns one response may spend fixing its documents.
ARTIFACT_FOLLOWUP_LIMIT = 2

EDIT_ARTIFACT_DESCRIPTION = (
    "Edit a document that already exists. Load the artifacts skill before "
    "you use this tool. This tool can't create a document: create one by "
    "writing it in a <artifact> tag in your reply. `old_string` must appear "
    "exactly once in the document's current source, unless `replace_all` is "
    "true; it is replaced with `new_string`. Edits can change the "
    "frontmatter. Each edit saves and renders a new version, and the result "
    "says whether it rendered. To rewrite most of a document, write the tag "
    "again with the same id instead."
)

QUARTO_YML = """project:
  type: default
format:
  html:
    embed-resources: true
    code-fold: true
    code-summary: "Code"
    df-print: kable
    fontsize: 0.9em
execute:
  warning: false
  message: false
"""

_THUMBNAIL = re.compile(r'<img[^>]*\ssrc="(data:image/png;base64,[A-Za-z0-9+/=]+)"')

Resolve = Callable[[str, Any], Any]


@dataclass
class Version:
    source: str
    # Where the version was written; None for one restored and not yet rendered.
    dir: Path | None


@dataclass
class Artifact:
    """A document. It exists from the moment its tag opens, and counts once it has a version."""

    id: str
    title: str
    versions: list[Version] = field(default_factory=list)
    units: list[dict[str, Any]] = field(default_factory=list)
    html: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    status: str = "writing"
    thumbnail: str | None = None
    # Why the latest version's files could not be written, or "".
    write_error: str = ""
    # Why a rewrite or edit since the latest version was refused, or "".
    notice: str = ""
    run: ArtifactRun | None = None
    rendered: concurrent.futures.Future[Any] | None = None


@dataclass
class _Stream:
    """A document whose tag is still streaming."""

    run: ArtifactRun
    title: str
    # The run on view before this stream took over, which gets the view back
    # if the stream is dropped.
    previous: ArtifactRun | None = None
    source: str = ""
    closed: bool = False
    update_cost: float = 0.0
    updated_at: float = 0.0
    timer: threading.Timer | None = None


@dataclass(frozen=True)
class Committed:
    version: int
    rendered: concurrent.futures.Future[KnitOutcome]
    run: ArtifactRun


class ArtifactStore:
    """A conversation's documents.

    ``resolve(method, arguments)`` answers a document's call to a
    ``commons`` method; the store never touches data sources itself.
    ``listener`` receives the view's events, from whichever thread a
    document's session answered on.
    """

    def __init__(self, resolve: Resolve, network: Network = "none") -> None:
        self.resolve = resolve
        self.network: Network = network
        self.listener: Callable[[dict[str, Any]], None] | None = None
        # The UI sets these, so a link in the chat opens its drawer.
        self.link_input: str | None = None
        self.link_view: str | None = None
        self.root = Path(tempfile.mkdtemp(prefix="commons-artifacts-"))
        self._lock = threading.RLock()
        self.artifacts: dict[str, Artifact] = {}
        self._streams: dict[str, _Stream] = {}
        # Runs still going, from a closed stream or an edit.
        self._runs: set[ArtifactRun] = set()
        # The runs an `edit_artifact` call is waiting on.
        self._edits: set[ArtifactRun] = set()
        # Documents from a restored conversation, rendered once they're needed.
        self.pending: dict[str, dict[str, Any]] = {}
        self.reminders: list[str] = []
        # Renders of streamed documents, which finish after the reply that wrote them.
        self._settling: list[concurrent.futures.Future[Any]] = []

    # ---- lifecycle ---------------------------------------------------------

    def reset(self) -> None:
        with self._lock:
            runs = list(self._runs) + [s.run for s in self._streams.values()]
            self._runs.clear()
            self._edits.clear()
            self.artifacts = {}
            self._streams = {}
            self.pending = {}
            self.reminders = []
            self._settling = []
        for run in runs:
            run.cancel()
        self.notify({"type": "reset"})

    def close(self) -> None:
        """Stop every run and remove the saved versions."""
        self.reset()
        shutil.rmtree(self.root, ignore_errors=True)

    def notify(self, event: dict[str, Any]) -> None:
        listener = self.listener
        if listener is None:
            return
        try:
            listener(event)
        # A broken view must not stop a run, even where warnings are errors.
        except Exception:
            logger.warning("A document event was not shown", exc_info=True)

    def remind(self, text: str) -> None:
        with self._lock:
            self.reminders.append(text)

    def take_reminders(self) -> list[ContentTurnReminder]:
        with self._lock:
            reminders, self.reminders = self.reminders, []
        return [
            ContentTurnReminder(text=f"<system-instruction>{text}</system-instruction>")
            for text in reminders
        ]

    def settled(self) -> concurrent.futures.Future[None]:
        """Settles once every streamed document closed since the last call has rendered."""
        with self._lock:
            settling, self._settling = self._settling, []
        return _all_settled(settling)

    # ---- documents ---------------------------------------------------------

    def get(self, id: Any) -> Artifact | None:
        """A document with a version. Getting a restored document renders it."""
        if not isinstance(id, str):
            return None
        with self._lock:
            if id not in self.artifacts and id in self.pending:
                self._materialize(id)
            artifact = self.artifacts.get(id)
            return artifact if artifact is not None and artifact.versions else None

    def streaming_run(self, id: str) -> ArtifactRun | None:
        """The run of a version of ``id`` still streaming, if there is one."""
        with self._lock:
            stream = self._streams.get(id)
            artifact = self.artifacts.get(id)
            # An edit made while the tag streams takes the view from it.
            if stream is None or artifact is None or artifact.run is not stream.run:
                return None
            return stream.run

    def ids(self) -> list[str]:
        with self._lock:
            ready = [id for id in self.artifacts if self.get(id) is not None]
            return ready + [id for id in self.pending if id not in ready]

    def rendered(self) -> concurrent.futures.Future[None]:
        """Settles once every document has rendered its latest version."""
        with self._lock:
            for id in list(self.pending):
                self.get(id)
            futures = [a.rendered for a in self.artifacts.values() if a.rendered]
        return _all_settled(futures)

    def values(self) -> dict[str, dict[str, Any]]:
        """Each document's title and the source of every version."""
        with self._lock:
            saved = {
                id: {"title": a.title, "sources": [v.source for v in a.versions]}
                for id, a in self.artifacts.items()
                if a.versions
            }
            for id, entry in self.pending.items():
                saved.setdefault(id, entry)
            return saved

    def restore(self, values: dict[str, Any]) -> None:
        with self._lock:
            for id, entry in values.items():
                # The id names the version's directory under the root.
                if not is_artifact_id(id) or not isinstance(entry, dict):
                    continue
                sources = [s for s in entry.get("sources") or [] if isinstance(s, str)]
                title = entry.get("title")
                if (
                    not isinstance(title, str)
                    or not sources
                    or id in self.artifacts
                    or id in self.pending
                ):
                    continue
                self.pending[id] = {"title": title, "sources": sources}

    def _materialize(self, id: str, select: bool = True) -> None:
        artifact = self._ensure(id)
        latest = artifact.versions.pop()
        self.commit(id, artifact.title, latest.source, select=select)

    def _ensure(self, id: str) -> Artifact:
        artifact = self.artifacts.get(id)
        if artifact is None:
            artifact = Artifact(id=id, title=id)
            # A restored document keeps its versions, which were never rendered here.
            pending = self.pending.pop(id, None)
            if pending is not None:
                artifact.title = pending["title"]
                artifact.versions = [Version(s, None) for s in pending["sources"]]
            self.artifacts[id] = artifact
        return artifact

    def _shelve(self, id: str) -> None:
        """Return a restored document to ``pending`` when its rewrite was dropped.

        A rewrite takes the document out of ``pending`` when its tag opens. If
        no version came of it, the restored one has still to render.
        """
        with self._lock:
            artifact = self.artifacts.get(id)
            if artifact is None or not artifact.versions or artifact.versions[-1].dir:
                return
            del self.artifacts[id]
            self.pending[id] = {
                "title": artifact.title,
                "sources": [v.source for v in artifact.versions],
            }

    def _new_run(self, artifact: Artifact, title: str) -> ArtifactRun:
        holder: list[ArtifactRun] = []

        def shown() -> bool:
            return (
                bool(holder)
                and not holder[0].cancelled
                and self.artifacts.get(artifact.id) is artifact
                and artifact.run is holder[0]
            )

        run = ArtifactRun(
            artifact.id,
            title,
            resolve=self.resolve,
            notify=self.notify,
            shown=shown,
            network=self.network,
        )
        holder.append(run)
        artifact.run = run
        return run

    # ---- the stream --------------------------------------------------------

    def scan_handler(self) -> Callable[[dict[str, Any]], str | None]:
        """The scanner's ``on_artifact``: streams each document into its own run.

        It is called on the chat's event loop, so it never waits for a
        session to close.
        """
        return self._on_scan

    def _on_scan(self, event: dict[str, Any]) -> str | None:
        kind = event["type"]
        id: str = event.get("id") or ""
        if kind == "open":
            with self._lock:
                artifact = self._ensure(id)
                old = self._streams.pop(id, None)
                previous = old.previous if old is not None else artifact.run
                self._streams[id] = _Stream(
                    run=self._new_run(artifact, event["title"]),
                    title=event["title"],
                    previous=previous,
                )
            if old is not None:
                old.run.cancel(wait=False)
            self.notify(event)
            return None
        if kind == "delta":
            with self._lock:
                stream = self._streams.get(id)
                if stream is None:
                    return None
                stream.source += event["text"]
            self._update_throttled(stream)
            return None
        if kind == "close":
            with self._lock:
                stream = self._streams.pop(id, None)
            run = stream.run if stream is not None else None
            if stream is not None:
                stream.closed = True
                if stream.timer is not None:
                    stream.timer.cancel()
            committed = self.commit(id, event["title"], event["body"], run=run)
            if isinstance(committed, str):
                if stream is not None:
                    self._give_back_view(id, stream, committed)
                self._shelve(id)
                self.remind(rejected_reminder(id, committed))
                return ""
            self._watch_streamed(id, run, committed)
            return self.link_html(id)
        # An error: the tag was malformed, too long, or never closed.
        stream = None
        if id:
            with self._lock:
                stream = self._streams.pop(id, None)
        if stream is None:
            self.notify(event)
        else:
            stream.run.cancel(wait=False)
            # When an edit has taken the view since, the view stays as it is.
            self._give_back_view(id, stream, after=event)
            self._shelve(id)
        self.remind(scan_reminder(event))
        return None

    def _give_back_view(
        self,
        id: str,
        stream: _Stream,
        notice: str = "",
        after: dict[str, Any] | None = None,
    ) -> None:
        """Show the version a dropped stream replaced, then say why it dropped.

        The view holds the dropped stream's pieces, and the version's run
        sends only the pieces that change, so the view gets all of them. A
        document with no version keeps the dropped pieces on view, since they
        are all there is of it. ``notice`` says why the stream was refused,
        and stays on view until the next version. ``after`` is the event that
        says why a stream dropped. Nothing is sent when an edit has taken the
        view since.
        """
        previous = stream.previous
        # The restored run can't send a piece between the copy and its send,
        # which would leave the view on the older copy.
        sending = previous.sending if previous is not None else contextlib.nullcontext()
        with self._lock, sending:
            artifact = self.artifacts.get(id)
            if artifact is None or artifact.run is not stream.run:
                return
            artifact.run = previous
            if artifact.versions and artifact.versions[-1].dir is None:
                # A restored version has nothing to show until it renders,
                # which can wait when there is no view.
                if self.listener is None:
                    return
                self._materialize(id, select=False)
            elif artifact.versions:
                # Not "select": the view may be showing another document.
                self.notify({**artifact_select_event(artifact), "type": "restore"})
            # The version replaced the view's notice, so the reason follows
            # it. Under the lock, so a version settling meanwhile sends its
            # status after both.
            if notice:
                self._refuse(id, notice)
            if after is not None:
                self.notify(after)

    def _refuse(self, id: str, reason: str) -> None:
        """Say why a version was refused, until the next one replaces the notice."""
        with self._lock:
            artifact = self.artifacts.get(id)
            if artifact is not None:
                artifact.notice = reason
                reason = artifact_failure(artifact)
            self.notify({"type": "rejected", "id": id, "error": reason})

    def _watch_streamed(
        self, id: str, run: ArtifactRun | None, committed: Committed
    ) -> None:
        artifact = self.artifacts.get(id)
        settled: concurrent.futures.Future[None] = concurrent.futures.Future()

        def done(future: concurrent.futures.Future[KnitOutcome]) -> None:
            try:
                outcome = future.result()
                current = self.artifacts.get(id) is artifact
                if outcome.errors and current and not (run and run.cancelled):
                    self.remind(errors_reminder(id, committed.version, outcome.errors))
            finally:
                settled.set_result(None)

        committed.rendered.add_done_callback(done)
        with self._lock:
            self._settling.append(settled)

    def _update_throttled(self, stream: _Stream) -> None:
        """Bring a streaming document's view up to date, at most a third of the time.

        Each update re-segments the whole source received so far, which takes
        longer as a document grows. While it streams, an update waits at
        least twice as long as the last one took; closing brings it up to date.
        """
        with self._lock:
            if stream.timer is not None:
                return
            interval = max(0.1, 2 * stream.update_cost)
            wait = interval - (time.monotonic() - stream.updated_at)
            if wait > 0:

                def later() -> None:
                    with self._lock:
                        stream.timer = None
                        if stream.closed:
                            return
                    self._update_timed(stream)

                stream.timer = threading.Timer(wait, later)
                stream.timer.daemon = True
                stream.timer.start()
                return
        self._update_timed(stream)

    def _update_timed(self, stream: _Stream) -> None:
        start = time.monotonic()
        stream.run.update(stream.source)
        stream.updated_at = time.monotonic()
        stream.update_cost = stream.updated_at - start

    # ---- versions ----------------------------------------------------------

    def commit(
        self,
        id: str,
        title: str,
        source: str,
        run: ArtifactRun | None = None,
        select: bool = True,
    ) -> Committed | str:
        """Validate and save a version, then finish running it.

        A streamed version's run has been going since its frontmatter
        arrived; an edited one gets a new run, which reuses the last
        version's outputs when none of its code changed. With ``select``
        false, the view keeps the document it shows. Returns the reason a
        version was refused, when it was.
        """
        try:
            doc = parse_artifact_document(source)
        except ArtifactInvalid as exc:
            if run is None:
                self._refuse(id, str(exc))
            else:
                # A streamed rewrite's view is given back with the reason,
                # unless an edit has taken the view since.
                run.cancel(wait=False)
            return str(exc)
        with self._lock:
            artifact = self._ensure(id)
            artifact.title = str(doc.frontmatter.get("title") or title)
            frontmatter = {**doc.frontmatter, "title": artifact.title}
            version = len(artifact.versions) + 1
            path = self.root / id / f"v{version}"
            artifact.versions.append(Version(source, path))
            artifact.status = "running"
            artifact.write_error = ""
            artifact.notice = ""
            retaken = False
            if run is None:
                run = self._rerun(artifact, doc.body)
            else:
                # An edit made while the tag streamed took the view from it.
                retaken = artifact.run is not run
                artifact.run = run
            self._runs.add(run)
        if select:
            title = artifact.title
            self.notify(
                {"type": "version", "id": id, "title": title, "version": version}
            )
        else:
            self.notify({**artifact_select_event(artifact), "type": "restore"})
        if retaken:
            # The run sent nothing while the edit was on view.
            with run.sending:
                self.notify({"type": "pieces", "id": id, **view_pieces(run.html())})
        rendered: concurrent.futures.Future[KnitOutcome] = concurrent.futures.Future()

        def settle(future: concurrent.futures.Future[KnitOutcome]) -> None:
            try:
                outcome = future.result()
            except Exception as exc:  # noqa: BLE001 - a failed render is its own outcome
                outcome = KnitOutcome(html=[], errors=[str(exc)])
            try:
                write_error = self._settle(
                    artifact, version, frontmatter, doc.body, run, outcome
                )
            except Exception as exc:  # noqa: BLE001 - whoever waits must hear back
                logger.warning("Version %d of %r did not settle: %s", version, id, exc)
                write_error = str(exc) or type(exc).__name__
            if write_error:
                outcome = dataclasses.replace(outcome, write_error=write_error)
            rendered.set_result(outcome)

        run.finish(source).add_done_callback(settle)
        artifact.rendered = rendered
        return Committed(version=version, rendered=rendered, run=run)

    def _rerun(self, artifact: Artifact, body: str) -> ArtifactRun:
        run = self._new_run(artifact, artifact.title)
        units = artifact_units(segment_artifact_body(body))

        def signature(units: Sequence[dict[str, Any]]) -> list[tuple[str, str]]:
            return [(u["kind"], u["text"]) for u in units]

        stopped = any(u.get("stopped") for u in artifact.units)
        if units and not stopped and signature(units) == signature(artifact.units):
            run.adopt(artifact.units)
        return run

    def _settle(
        self,
        artifact: Artifact,
        version: int,
        frontmatter: dict[str, Any],
        body: str,
        run: ArtifactRun,
        outcome: KnitOutcome,
    ) -> str:
        """Record a finished run and write its files.

        Returns why the files could not be written, or ``""``.
        """
        with self._lock:
            self._runs.discard(run)
            if self.artifacts.get(artifact.id) is not artifact or run.cancelled:
                return ""
            latest = version == len(artifact.versions)
            # A rewrite can be streaming before it becomes a version, so only
            # the run on view updates the view.
            shown = latest and artifact.run is run
            if latest:
                artifact.html = list(outcome.html)
                artifact.errors = list(outcome.errors)
                artifact.status = "ready"
                artifact.units = run.units()
                artifact.thumbnail = thumbnail(artifact.units)
            path = artifact.versions[version - 1].dir
        if shown:
            self.notify(
                {
                    "type": "thumbnail",
                    "id": artifact.id,
                    "src": artifact.thumbnail or "",
                }
            )
        write_error = ""
        if path is not None:
            try:
                write_artifact_dir(path, frontmatter, body)
                (path / "report.html").write_text(
                    artifact_document_html(artifact.title, outcome.html),
                    encoding="utf-8",
                )
            except Exception as exc:  # noqa: BLE001 - the caller reports it
                write_error = str(exc) or type(exc).__name__
                logger.warning(
                    "Version %d of %r was not written: %s",
                    version,
                    artifact.id,
                    write_error,
                )
        # The check and the send are one step, so a newer version that
        # settles meanwhile can't be overwritten by this one's status.
        with self._lock:
            latest = version == len(artifact.versions)
            if latest:
                artifact.write_error = write_error
            # Whether the run is on view now: a rewrite may have dropped
            # since, giving the view back to it.
            current = self.artifacts.get(artifact.id) is artifact
            if current and latest and artifact.run is run:
                self.notify(
                    {
                        "type": "status",
                        "id": artifact.id,
                        "status": "ready",
                        "error": artifact_failure(artifact) or None,
                    }
                )
        return write_error

    # ---- editing -----------------------------------------------------------

    def edit(
        self, id: str, old_string: str, new_string: str, replace_all: bool = False
    ) -> concurrent.futures.Future[ContentToolResult]:
        """Save an edit as a new version; settles with the tool's result once it renders."""
        artifact = self.get(id)
        if artifact is None:
            ids = self.ids()
            message = f"There is no document with id {id!r}."
            if ids:
                message += " Documents in this conversation: " + ", ".join(
                    repr(i) for i in ids
                )
                message += "."
            message += (
                " To create a document, write it in a <artifact> tag in your reply."
            )
            raise ValueError(message)
        current = artifact.versions[-1].source
        source = apply_artifact_edit(current, old_string, new_string, replace_all)
        committed = self.commit(id, artifact.title, source)
        if isinstance(committed, str):
            raise ValueError(f"The edit was not saved: {committed}")  # noqa: TRY004
        result: concurrent.futures.Future[ContentToolResult] = (
            concurrent.futures.Future()
        )

        def done(future: concurrent.futures.Future[KnitOutcome]) -> None:
            with self._lock:
                self._edits.discard(committed.run)
            # False when the caller has given up on the edit.
            if result.set_running_or_notify_cancel():
                result.set_result(
                    self._edit_result(artifact, committed.version, future.result())
                )

        with self._lock:
            self._edits.add(committed.run)
        committed.rendered.add_done_callback(done)
        return result

    def stop_edits(self) -> None:
        """Stop the code of every edit still rendering, as the stop button asks.

        Each edit's version stays saved, with an error where its code stopped.
        """
        with self._lock:
            runs = list(self._edits)
        for run in runs:
            run.stop()

    def _edit_result(
        self, artifact: Artifact, version: int, outcome: KnitOutcome
    ) -> ContentToolResult:
        if self.artifacts.get(artifact.id) is not artifact:
            return tool_result(
                "The conversation was cleared before the edit finished.",
                title="Cancelled edit",
            )
        value = f"Saved version {version} of `{artifact.id}`."
        if outcome.write_error:
            value += (
                " Its files could not be written, so the user can open it here"
                f" but not from disk: {outcome.write_error}"
            )
        if outcome.errors:
            value += (
                " It ran with errors, which the user sees in the document:\n\n"
                + "\n".join(f"- {e}" for e in outcome.errors)
            )
        return tool_result(
            value, title=f"Edited {artifact.title}", html=self.link_html(artifact.id)
        )

    def link_html(self, id: str) -> str:
        """Opens the document's latest version, wherever in the chat it appears."""
        artifact = self.artifacts.get(id)
        return self._link_html(id, artifact.title if artifact is not None else id)

    def _link_html(self, id: str, title: str) -> str:
        attrs = {"artifact": id, "view": self.link_view, "input": self.link_input}
        rendered = " ".join(
            f'{name}="{html.escape(value, quote=True)}"'
            for name, value in attrs.items()
            if value is not None
        )
        return f"<commons-artifact-link {rendered}>{html.escape(title)}</commons-artifact-link>"

    def saved_link_html(self, id: str, title: str, source: str) -> str:
        """The link shown when ``source`` was saved as a version, else "".

        A rewrite the store refused is not a version, so it has no link. A
        restored document is not rendered.
        """
        with self._lock:
            artifact = self.artifacts.get(id)
            pending = self.pending.get(id)
            if artifact is not None and artifact.versions:
                saved = [v.source for v in artifact.versions]
            else:
                saved = pending["sources"] if pending is not None else []
        if source not in saved:
            return ""
        doc = parse_artifact_document(source)
        return self._link_html(id, str(doc.frontmatter.get("title") or title))

    # ---- outside a stream --------------------------------------------------

    def save_turn_documents(self, turns: Sequence[Any], *, echo: bool = True) -> None:
        """Save the documents written in ``turns`` and say where each was written.

        Outside a stream nothing scans the reply as it arrives, so
        ``chat()`` saves its documents after the fact.
        """
        committed: list[tuple[str, Committed | str]] = []
        unread: list[str] = []

        def on_artifact(event: dict[str, Any]) -> None:
            if event["type"] == "close":
                committed.append(
                    (
                        event["id"],
                        self.commit(event["id"], event["title"], event["body"]),
                    )
                )
            elif event["type"] == "error":
                unread.append(scan_reminder(event))

        for turn in turns:
            if getattr(turn, "role", None) != "assistant":
                continue
            scanner = CitationScanner([], on_artifact=on_artifact)
            scanner.feed(turn_text(turn))
            scanner.finish()

        for problem in unread:
            self.remind(problem)
            warnings.warn(problem, stacklevel=3)
        for id, item in committed:
            if isinstance(item, str):
                self.remind(rejected_reminder(id, item))
                warnings.warn(f"Document {id!r} was not saved: {item}", stacklevel=3)
                continue
            outcome = item.rendered.result()
            artifact = self.get(id)
            path = (
                artifact.versions[item.version - 1].dir
                if artifact is not None
                else None
            )
            report = path / "report.html" if path is not None else None
            if outcome.write_error:
                warnings.warn(
                    f"Document {id!r} could not be written: {outcome.write_error}",
                    stacklevel=3,
                )
                report = None
            if outcome.errors:
                self.remind(errors_reminder(id, item.version, outcome.errors))
                where = f"; see {report}" if report is not None else ""
                warnings.warn(
                    f"Document {id!r} ran with errors{where}.\n"
                    + "\n".join(f"- {e}" for e in outcome.errors),
                    stacklevel=3,
                )
            elif echo and report is not None:
                print(f"Knitted {id!r} to {report}.")


# ---- the edit_artifact tool ------------------------------------------------


def edit_artifact_tools(store: ArtifactStore) -> tuple[Tool, Tool]:
    """The async ``edit_artifact`` a stream registers, and the sync one ``chat()`` swaps in."""

    async def edit_artifact(
        id: str, old_string: str, new_string: str, replace_all: bool = False
    ) -> ContentToolResult:
        return await asyncio.wrap_future(
            store.edit(id, old_string, new_string, replace_all)
        )

    def edit_artifact_sync(
        id: str, old_string: str, new_string: str, replace_all: bool = False
    ) -> ContentToolResult:
        return store.edit(id, old_string, new_string, replace_all).result()

    parameters = {
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "The document's id."},
            "old_string": {
                "type": "string",
                "description": "Exact text to replace, with enough context to be unique.",
            },
            "new_string": {"type": "string", "description": "The replacement text."},
            "replace_all": {
                "type": "boolean",
                "description": "Replace every occurrence of `old_string`.",
            },
        },
        "required": ["id", "old_string", "new_string"],
        "additionalProperties": False,
    }
    annotations: Any = {"title": "Editing a document", "readOnlyHint": False}

    def build(func: Callable[..., Any]) -> Tool:
        return Tool(
            func=func,
            name="edit_artifact",
            description=EDIT_ARTIFACT_DESCRIPTION,
            parameters=parameters,
            annotations=annotations,
        )

    return build(edit_artifact), build(edit_artifact_sync)


# ---- restoring documents from turns ----------------------------------------


def turns_artifact_values(turns: Sequence[Any]) -> dict[str, dict[str, Any]]:
    """The documents ``turns`` wrote, in the form ``ArtifactStore.values()`` returns.

    Each tag, and each edit whose result says it was saved, replayed in
    order without rendering. A tag is validated as a commit does, so a
    rejected one adds no version here either.
    """
    values: dict[str, dict[str, Any]] = {}

    def add_version(id: str, title: str, source: str) -> None:
        try:
            doc = parse_artifact_document(source)
        except ArtifactInvalid:
            return
        entry = values.get(id)
        values[id] = {
            "title": str(doc.frontmatter.get("title") or title),
            "sources": [*(entry["sources"] if entry else []), source],
        }

    def on_artifact(event: dict[str, Any]) -> None:
        if event["type"] == "close":
            add_version(event["id"], event["title"], event["body"])

    for turn in turns:
        if getattr(turn, "role", None) == "assistant":
            scanner = CitationScanner([], on_artifact=on_artifact)
            scanner.feed(turn_text(turn))
            scanner.finish()
            continue
        for content in getattr(turn, "contents", []):
            edit = saved_edit(content)
            entry = values.get(edit["id"]) if edit is not None else None
            if edit is None or entry is None:
                continue
            try:
                source = apply_artifact_edit(
                    entry["sources"][-1],
                    edit.get("old_string", ""),
                    edit.get("new_string", ""),
                    bool(edit.get("replace_all")),
                )
            except ValueError:
                continue
            add_version(edit["id"], entry["title"], source)
    return values


def saved_edit(content: Any) -> dict[str, Any] | None:
    """The arguments of an edit_artifact call whose result says it saved a version."""
    if not isinstance(content, ContentToolResult) or content.error is not None:
        return None
    request = content.request
    if request is None or request.name != "edit_artifact":
        return None
    value = content.value
    if not isinstance(value, str) or not value.startswith("Saved version "):
        return None
    arguments = request.arguments
    if not isinstance(arguments, dict) or not isinstance(arguments.get("id"), str):
        return None
    return arguments


def turn_text(turn: Any) -> str:
    return "".join(
        content.text
        for content in getattr(turn, "contents", [])
        if isinstance(content, ContentText)
        and not isinstance(content, ContentTurnReminder)
    )


# ---- files -----------------------------------------------------------------


def write_artifact_dir(path: Path, frontmatter: dict[str, Any], body: str) -> None:
    """Write a version as a Quarto project: `_quarto.yml` and `report.qmd`."""
    path.mkdir(parents=True, exist_ok=True)
    (path / "_quarto.yml").write_text(QUARTO_YML, encoding="utf-8")
    front = yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True)
    (path / "report.qmd").write_text(f"---\n{front}---\n\n{body}", encoding="utf-8")


def thumbnail(units: Sequence[dict[str, Any]]) -> str | None:
    """The first figure a cell drew, for the document's link to preview.

    Only an embedded PNG qualifies, so the chat page never fetches anything
    for it.
    """
    for unit in units:
        if unit.get("kind") != "cell" or not isinstance(unit.get("html"), str):
            continue
        match = _THUMBNAIL.search(unit["html"])
        if match:
            return match.group(1)
    return None


# ---- reminders -------------------------------------------------------------


def scan_reminder(event: dict[str, Any]) -> str:
    id = event.get("id")
    what = "A document" if id is None else f"The document `{id}`"
    why = {
        "malformed": (
            "had a malformed opening tag. Start it on its own line as "
            '`<artifact id="short-id" title="Title">`, with a lowercase id.'
        ),
        "too_long": "was too long.",
        "unclosed": "was never closed with `</artifact>`.",
    }[event["reason"]]
    return f"{what} {why} It was not saved."


def rejected_reminder(id: str, error: str) -> str:
    return f"The document `{id}` was not saved: {error} Fix it and write it again."


def artifact_failure(artifact: Artifact) -> str:
    """What the view's notice says about ``artifact``, or ``""``."""
    failure = ""
    if artifact.errors and not artifact.html:
        failure = artifact.errors[0]
    elif artifact.write_error:
        failure = write_failure_notice(artifact.write_error)
    return " ".join(part for part in (failure, artifact.notice) if part)


def artifact_select_event(
    artifact: Artifact, streaming: ArtifactRun | None = None
) -> dict[str, Any]:
    """Everything the view needs to show ``artifact`` from scratch.

    ``streaming`` is the run of a version still being written, which is what
    the view shows while it exists. Empty strings rather than None, which the
    view would read as set.
    """
    failure = artifact_failure(artifact)
    status = artifact.status
    # A version on its way has sent only the pieces that changed, so the view
    # needs all of them from its run rather than the last version's.
    if streaming is not None:
        pieces = streaming.html()
        front_error = streaming.front_error
        if front_error is None:
            status, failure = "writing", ""
        else:
            status, failure = "failed", front_error
    elif (
        artifact.status != "ready"
        and artifact.run is not None
        and not artifact.run.cancelled
    ):
        pieces = artifact.run.html()
    else:
        pieces = artifact.html
    return {
        "type": "select",
        "id": artifact.id,
        "title": artifact.title if streaming is None else streaming.heading,
        **view_pieces(pieces),
        "status": status,
        "error": failure,
        "thumbnail": artifact.thumbnail or "",
    }


def view_pieces(pieces: Sequence[str]) -> dict[str, Any]:
    """Every piece of a document, as the view's events send them."""
    return {
        "pieces": [{"index": i, "html": h} for i, h in enumerate(pieces)],
        "count": len(pieces),
    }


def write_failure_notice(error: str) -> str:
    """What the view tells the user when a version's files were not written."""
    return f"This version could not be saved to disk: {error}"


def errors_reminder(id: str, version: int, errors: Sequence[str]) -> str:
    return (
        f"Version {version} of the document `{id}` ran with errors, which the "
        "user sees in the document. Fix them with edit_artifact.\n\n"
        + "\n".join(f"- {e}" for e in errors)
    )


def _all_settled(
    futures: Sequence[concurrent.futures.Future[Any]],
) -> concurrent.futures.Future[None]:
    done: concurrent.futures.Future[None] = concurrent.futures.Future()
    remaining = [len(futures)]
    lock = threading.Lock()
    if not futures:
        done.set_result(None)
        return done

    def one(_: Any) -> None:
        with lock:
            remaining[0] -= 1
            last = remaining[0] == 0
        if last:
            done.set_result(None)

    for future in futures:
        future.add_done_callback(one)
    return done
