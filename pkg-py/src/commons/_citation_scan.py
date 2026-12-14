"""Project a model's streamed text for display, holding reserved markup back.

The projection is shared cross-language and enforced by the ``citation_scan``
cases in ``tests/shared/citations.json``; change that fixture, not just this
file. ``pkg-r/R/citation-scan.R`` implements the same contract for R.

Reserved markup is anything the display layer treats as trusted: a
``<citation>`` block, which becomes an aside only once its quote
verifies, and a ``<shiny-aside>``, which the model must never be able to author.
An ``<artifact>`` element is a document the model writes: its body goes to an
artifact handler instead of the chat, as ``tests/shared/artifact-scan.json``
pins.
Output cannot depend on where a chunk boundary falls, so text that could still
grow into a reserved tag is held back until the next chunk decides it.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from ._citations import (
    CitationDecision,
    CorpusEntry,
    citation_aside_html,
    match_citation,
    parse_commons_citation,
)

__all__ = ["ArtifactHandler", "CitationScanner", "parse_artifact_attributes"]

CITATION_OPEN = "<citation>"
CITATION_CLOSE = "</citation>"
# Attributes may follow, so the opening aside tag is matched without its bracket.
ASIDE_OPEN = "<shiny-aside"
ASIDE_CLOSE = "</shiny-aside>"

# An open tag with attributes and a bare one are separate literals, so neither
# matches a longer element name such as the chip's.
ARTIFACT_OPEN = "<artifact "
ARTIFACT_OPEN_BARE = "<artifact>"
ARTIFACT_CLOSE = "</artifact>"
ARTIFACT_HEADER_CAP = 1024
ARTIFACT_BODY_CAP = 200_000

# A body this large is a runaway rather than a citation. Past it the element is
# abandoned, which is what keeps an unclosed tag from buffering without limit.
ELEMENT_BODY_CAP = 16384

# Receives each artifact event as it streams: `open`, `delta`, `close`, or
# `error`. Whatever it returns for `close` takes the element's place in the
# projected text.
ArtifactHandler = Callable[[dict[str, Any]], str | None]

_Mode = Literal["text", "citation", "discard", "artifact_header", "artifact"]
_Action = Literal["citation", "aside", "artifact", "drop", "close"]

# Matched as patterns rather than by lowercasing the buffer: Python's str.lower()
# can change a string's length, which would shift every position that follows.
# Case folds for ASCII letters only, so a dotless or dotted I is not an `i`.
_FOLD = re.IGNORECASE | re.ASCII
_LITERALS = {
    literal: re.compile(re.escape(literal), _FOLD)
    for literal in (
        CITATION_OPEN,
        CITATION_CLOSE,
        ASIDE_OPEN,
        ASIDE_CLOSE,
        ARTIFACT_OPEN,
        ARTIFACT_OPEN_BARE,
        ARTIFACT_CLOSE,
    )
}
_PREFIXES = {
    literal: [
        re.compile(re.escape(literal[:length]) + r"\Z", _FOLD)
        for length in range(len(literal))
    ]
    for literal in _LITERALS
}
# An opening tag only counts at the start of a line, so prose that mentions it
# mid-sentence survives. Each literal has two patterns: one for a buffer that
# starts mid-line and one for a buffer that starts a line.
_ANCHORED = {
    literal: (
        re.compile(r"(?<=\n)" + re.escape(literal), _FOLD),
        re.compile(r"(?:^|(?<=\n))" + re.escape(literal), _FOLD),
    )
    for literal in (CITATION_OPEN, ARTIFACT_OPEN, ARTIFACT_OPEN_BARE)
}
_ATTRIBUTE = re.compile(r"([A-Za-z][A-Za-z0-9_-]*)[ \t]*=[ \t]*(\"[^\"]*\"|'[^']*')")
_ARTIFACT_ID = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")


def parse_artifact_attributes(header: str) -> dict[str, str] | None:
    """The id and title in an artifact's open tag, or None when it is malformed.

    The header is quoted attributes only. An id is required and names a
    directory, so it is a lowercase slug; the title defaults to it. A repeated
    attribute keeps its first value.
    """
    if _ATTRIBUTE.sub("", header).strip(" \t"):
        return None
    attrs: dict[str, str] = {}
    for match in _ATTRIBUTE.finditer(header):
        attrs.setdefault(match.group(1).lower(), match.group(2)[1:-1])
    artifact_id = attrs.get("id")
    if not is_artifact_id(artifact_id):
        return None
    assert artifact_id is not None
    title = attrs.get("title", "").strip()
    return {"id": artifact_id, "title": title or artifact_id}


def is_artifact_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= 64
        and _ARTIFACT_ID.fullmatch(value) is not None
    )


@dataclass(frozen=True)
class _Event:
    """A reserved literal found in the buffer, and what to do with it."""

    pos: int
    length: int
    action: _Action


def _find(literal: str, buffer: str) -> re.Match[str] | None:
    """Locate the first occurrence of a reserved literal in the buffer."""
    return _LITERALS[literal].search(buffer)


def _held_back(buffer: str, literal: str, at_line_start: bool | None = None) -> int:
    """Length of the longest buffer suffix that could still grow into ``literal``.

    Pass ``at_line_start`` for a literal that only counts at the start of a
    line, so a tail that could never open an element is emitted rather than
    held; leave it None for the literals that count at any position.
    """
    for length in range(min(len(buffer), len(literal) - 1), 0, -1):
        start = len(buffer) - length
        if at_line_start is not None:
            anchored = at_line_start if start == 0 else buffer[start - 1] == "\n"
            if not anchored:
                continue
        if _PREFIXES[literal][length].match(buffer, start):
            return length
    return 0


class CitationScanner:
    """Rewrite verified citations and drop every other reserved element.

    Feed the model's chunks in and emit what is safe to display now. The
    scanner projects text for display and never rewrites what the caller
    stores, so the turn keeps the model's own words.

    ``citation_scanner()`` in ``pkg-r/R/citation-scan.R`` is the R side of the
    same contract, and the ``citation_scan`` and ``citation_holdback`` cases in
    ``tests/shared/citations.json`` hold the two to the same output.
    """

    def __init__(
        self,
        corpus: Sequence[CorpusEntry] = (),
        *,
        max_element_bytes: int = ELEMENT_BODY_CAP,
        on_artifact: ArtifactHandler | None = None,
    ) -> None:
        self._corpus = list(corpus)
        self._cap = max_element_bytes
        self._buffer = ""
        self._mode: _Mode = "text"
        self._at_line_start = True
        self._discard_close: str | None = None
        self._candidates: list[CitationDecision] = []
        self._out: list[str] = []
        self._on_artifact = on_artifact
        self._artifact: dict[str, Any] | None = None

    def feed(self, chunk: str) -> str:
        """Consume a stream chunk and return the text safe to emit now."""
        self._buffer += chunk
        self._out = []
        while self._step():
            pass
        return "".join(self._out)

    def finish(self) -> str:
        """Flush held-back text at end of stream."""
        if self._mode == "text":
            flushed, self._buffer = self._buffer, ""
            return flushed
        # Incomplete model-authored markup must never reach the display.
        if self._mode in ("artifact_header", "artifact"):
            self._fail_artifact("unclosed")
        self._buffer = ""
        self._mode = "text"
        self._discard_close = None
        return ""

    @property
    def candidates(self) -> list[CitationDecision]:
        """Every candidate citation and its verdict, in the order they arrived."""
        return list(self._candidates)

    @property
    def any_verified(self) -> bool:
        """Whether any candidate's quote was found in the corpus."""
        return any(candidate.status == "accepted" for candidate in self._candidates)

    def _step(self) -> bool:
        """Advance once. True when the buffer moved and another step may apply."""
        if self._mode == "text":
            return self._step_text()
        if self._mode == "citation":
            return self._step_citation()
        if self._mode == "artifact_header":
            return self._step_artifact_header()
        if self._mode == "artifact":
            return self._step_artifact()
        return self._step_discard()

    def _step_text(self) -> bool:
        """Emit plain text up to the next reserved literal, or up to the holdback."""
        event = self._find_text_event()
        if event is not None:
            prefix = self._buffer[: event.pos]
            literal = self._buffer[event.pos : event.pos + event.length]
            self._emit(prefix)
            self._note_line_start(prefix)
            self._buffer = self._buffer[event.pos + event.length :]
            if event.action == "citation":
                self._mode = "citation"
            elif event.action == "aside":
                self._begin_discard(ASIDE_CLOSE)
            elif event.action == "artifact":
                self._mode = "artifact_header"
                # The bare literal has already consumed the header's closing `>`.
                if literal.endswith(">"):
                    self._buffer = ">" + self._buffer
            else:
                self._note_line_start(literal)
            return True

        flush_to = len(self._buffer) - self._holdback_length()
        if flush_to > 0:
            flushed = self._buffer[:flush_to]
            self._emit(flushed)
            self._note_line_start(flushed)
            self._buffer = self._buffer[flush_to:]
        return False

    def _step_citation(self) -> bool:
        """Close, abandon, or keep buffering the citation body being collected."""
        event = self._find_reserved_event()
        if event is not None and event.action == "close" and event.pos <= self._cap:
            body = self._buffer[: event.pos]
            self._buffer = self._buffer[event.pos + event.length :]
            self._close_citation(body)
            self._mode = "text"
            self._at_line_start = False
            return True
        # Any other reserved literal inside the body means the element is not a
        # citation at all, so it is abandoned rather than parsed.
        if event is not None:
            self._begin_discard(CITATION_CLOSE)
            return True
        if self._confirmed_body_length() > self._cap:
            self._begin_discard(CITATION_CLOSE)
            return True
        return False

    def _step_discard(self) -> bool:
        """Drop buffered text through the close tag of the element being discarded."""
        assert self._discard_close is not None
        match = _find(self._discard_close, self._buffer)
        if match is not None:
            self._note_line_start(self._buffer[: match.end()])
            self._buffer = self._buffer[match.end() :]
            self._mode = "text"
            self._discard_close = None
            return True

        drop_to = len(self._buffer) - _held_back(self._buffer, self._discard_close)
        if drop_to > 0:
            self._note_line_start(self._buffer[:drop_to])
            self._buffer = self._buffer[drop_to:]
        return False

    def _step_artifact_header(self) -> bool:
        """Parse the open tag's attributes once its `>` arrives."""
        end = self._buffer.find(">")
        newline = self._buffer.find("\n")
        if end == -1:
            if newline != -1 or len(self._buffer) > ARTIFACT_HEADER_CAP:
                self._fail_artifact("malformed")
                self._begin_discard(ARTIFACT_CLOSE)
                return True
            return False
        if (newline != -1 and newline < end) or end > ARTIFACT_HEADER_CAP:
            # The `>` belongs to later text, perhaps the close tag the discard
            # waits for, so it stays in the buffer.
            self._fail_artifact("malformed")
            self._begin_discard(ARTIFACT_CLOSE)
            return True
        header = self._buffer[:end]
        self._buffer = self._buffer[end + 1 :]
        attrs = parse_artifact_attributes(header)
        if attrs is None:
            self._fail_artifact("malformed")
            self._begin_discard(ARTIFACT_CLOSE)
            return True
        self._artifact = {**attrs, "body": [], "length": 0}
        self._notify({"type": "open", "id": attrs["id"], "title": attrs["title"]})
        self._mode = "artifact"
        return True

    def _step_artifact(self) -> bool:
        """Stream the body to the handler, up to the close tag or the holdback."""
        artifact = self._artifact
        assert artifact is not None
        match = _find(ARTIFACT_CLOSE, self._buffer)
        take = (
            len(self._buffer) - _held_back(self._buffer, ARTIFACT_CLOSE)
            if match is None
            else match.start()
        )
        if artifact["length"] + take > ARTIFACT_BODY_CAP:
            self._fail_artifact("too_long")
            self._begin_discard(ARTIFACT_CLOSE)
            return True
        if take > 0:
            text = self._buffer[:take]
            artifact["body"].append(text)
            artifact["length"] += take
            self._notify({"type": "delta", "id": artifact["id"], "text": text})
        if match is None:
            self._buffer = self._buffer[take:]
            return False
        self._buffer = self._buffer[match.end() :]
        self._emit(
            self._notify(
                {
                    "type": "close",
                    "id": artifact["id"],
                    "title": artifact["title"],
                    "body": "".join(artifact["body"]),
                }
            )
        )
        self._artifact = None
        self._mode = "text"
        self._at_line_start = False
        return True

    def _notify(self, event: dict[str, Any]) -> str:
        if self._on_artifact is None:
            return ""
        return self._on_artifact(event) or ""

    def _fail_artifact(self, reason: str) -> None:
        artifact_id = self._artifact["id"] if self._artifact is not None else None
        self._notify({"type": "error", "id": artifact_id, "reason": reason})
        self._artifact = None

    def _find_text_event(self) -> _Event | None:
        """Find the earliest reserved literal that matters while in text mode."""
        which = 1 if self._at_line_start else 0
        found: list[tuple[re.Match[str] | None, int, _Action]] = [
            (
                _ANCHORED[CITATION_OPEN][which].search(self._buffer),
                len(CITATION_OPEN),
                "citation",
            ),
            (
                _ANCHORED[ARTIFACT_OPEN][which].search(self._buffer),
                len(ARTIFACT_OPEN),
                "artifact",
            ),
            (
                _ANCHORED[ARTIFACT_OPEN_BARE][which].search(self._buffer),
                len(ARTIFACT_OPEN_BARE),
                "artifact",
            ),
            (_find(ASIDE_OPEN, self._buffer), len(ASIDE_OPEN), "aside"),
            # A close tag with no open one is stray markup and is dropped, but
            # it leaves the text around it alone.
            (_find(CITATION_CLOSE, self._buffer), len(CITATION_CLOSE), "drop"),
            (_find(ASIDE_CLOSE, self._buffer), len(ASIDE_CLOSE), "drop"),
            (_find(ARTIFACT_CLOSE, self._buffer), len(ARTIFACT_CLOSE), "drop"),
        ]
        events = [
            _Event(match.start(), length, action)
            for match, length, action in found
            if match is not None
        ]
        return min(events, key=lambda event: event.pos, default=None)

    def _find_reserved_event(self) -> _Event | None:
        """Find the earliest reserved literal inside a citation body."""
        found: list[tuple[re.Match[str] | None, int, _Action]] = [
            (_find(CITATION_OPEN, self._buffer), len(CITATION_OPEN), "drop"),
            (_find(CITATION_CLOSE, self._buffer), len(CITATION_CLOSE), "close"),
            (_find(ASIDE_OPEN, self._buffer), len(ASIDE_OPEN), "drop"),
            (_find(ASIDE_CLOSE, self._buffer), len(ASIDE_CLOSE), "drop"),
        ]
        events = [
            _Event(match.start(), length, action)
            for match, length, action in found
            if match is not None
        ]
        return min(events, key=lambda event: event.pos, default=None)

    def _confirmed_body_length(self) -> int:
        """Body length so far, less a partial close tag that may still complete.

        Counting the partial tag would let a chunk boundary push an in-range
        body over the cap.
        """
        return len(self._buffer) - _held_back(self._buffer, CITATION_CLOSE)

    def _holdback_length(self) -> int:
        """Longest buffer tail that could still grow into any reserved literal."""
        return max(
            _held_back(self._buffer, CITATION_OPEN, self._at_line_start),
            _held_back(self._buffer, ARTIFACT_OPEN, self._at_line_start),
            _held_back(self._buffer, ARTIFACT_OPEN_BARE, self._at_line_start),
            _held_back(self._buffer, ASIDE_OPEN),
            _held_back(self._buffer, ARTIFACT_CLOSE),
            _held_back(self._buffer, CITATION_CLOSE),
            _held_back(self._buffer, ASIDE_CLOSE),
        )

    def _close_citation(self, body: str) -> None:
        """Parse a completed citation body, record its verdict, and emit if verified."""
        parsed = parse_commons_citation(body)
        if parsed is None:
            self._candidates.append(CitationDecision(quote=None, status="malformed"))
            return
        entry = match_citation(parsed.quote, self._corpus)
        if entry is None:
            self._candidates.append(
                CitationDecision(quote=parsed.quote, status="rejected")
            )
            return
        self._emit(
            citation_aside_html(
                parsed.quote, parsed.explanation, entry.label, entry.kind
            )
        )
        self._candidates.append(
            CitationDecision(
                quote=parsed.quote,
                status="accepted",
                label=entry.label,
                kind=entry.kind,
            )
        )

    def _begin_discard(self, close_literal: str) -> None:
        """Enter discard mode, dropping everything through ``close_literal``."""
        self._mode = "discard"
        self._discard_close = close_literal

    def _emit(self, text: str) -> None:
        """Queue text for the current chunk's output."""
        if text:
            self._out.append(text)

    def _note_line_start(self, original: str) -> None:
        """Update whether the next text sits at a line start, per the model's text."""
        # Tag anchoring follows the model's own text, not the projected output.
        if original:
            self._at_line_start = original.endswith("\n")
