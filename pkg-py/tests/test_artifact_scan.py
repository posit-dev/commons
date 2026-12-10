"""How the streaming scanner hands an <artifact> element to its handler.

The body is a document, so it must never reach the chat, and the events must
not depend on where chunk boundaries fall. tests/shared/artifact-scan.json
pins this for both packages.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import Any

import pytest

from commons._citation_scan import (
    ARTIFACT_BODY_CAP,
    ARTIFACT_HEADER_CAP,
    CitationScanner,
)

from ._shared import load_shared_fixture

SPEC: dict[str, Any] = load_shared_fixture("artifact-scan")
PAD_TOKEN = "{{pad}}"
SPLIT_TOKEN = "{{split}}"


def _chunkings(text: str, explicit: list[str]) -> Iterator[tuple[str, list[str]]]:
    yield "the whole text", [text]
    if len(explicit) > 1:
        yield "the fixture's feed boundaries", explicit
    if len(text) <= SPEC["exhaustive_split_max_chars"]:
        yield "one character at a time", list(text)
        for at in range(1, len(text)):
            yield f"a split at {at}", [text[:at], text[at:]]


def _merge_deltas(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    failed = {event["id"] for event in events if event["type"] == "error"}
    merged: list[dict[str, Any]] = []
    for event in events:
        if event["type"] == "delta":
            if event["id"] in failed:
                continue
            last = merged[-1] if merged else None
            if (
                last is not None
                and last["type"] == "delta"
                and last["id"] == event["id"]
            ):
                merged[-1] = {**last, "text": last["text"] + event["text"]}
                continue
        merged.append(event)
    return merged


def scan(chunks: Sequence[str]) -> tuple[str, list[dict[str, Any]]]:
    events: list[dict[str, Any]] = []

    def handler(event: dict[str, Any]) -> str | None:
        events.append(event)
        if event["type"] == "close":
            return SPEC["close_result"].replace("{id}", event["id"])
        return None

    scanner = CitationScanner(on_artifact=handler)
    text = "".join(scanner.feed(chunk) for chunk in chunks) + scanner.finish()
    return text, _merge_deltas(events)


def _expand(value: Any, pad: str) -> Any:
    if isinstance(value, str):
        return value.replace(PAD_TOKEN, pad)
    if isinstance(value, list):
        return [_expand(item, pad) for item in value]
    if isinstance(value, dict):
        return {key: _expand(item, pad) for key, item in value.items()}
    return value


def test_the_caps_match_the_shared_fixture() -> None:
    assert SPEC["cases"]
    assert ARTIFACT_BODY_CAP == SPEC["artifact_body_cap"]
    assert ARTIFACT_HEADER_CAP == SPEC["artifact_header_cap"]


@pytest.mark.parametrize("case", SPEC["cases"], ids=lambda case: case["name"])
def test_the_scanner_streams_artifacts_as_the_shared_cases_say(
    case: dict[str, Any],
) -> None:
    pad_spec = case.get("pad")
    pad = pad_spec["char"] * pad_spec["artifact_body_length"] if pad_spec else ""
    text = _expand(case["text"].replace(SPLIT_TOKEN, ""), pad)
    chunks = _expand(case["text"], pad).split(SPLIT_TOKEN)
    expected_text = _expand(case["expected_text"], pad)
    expected_events = _expand(case["events"], pad)

    for how, chunking in _chunkings(text, chunks):
        got_text, got_events = scan(chunking)
        assert got_text == expected_text, how
        assert got_events == expected_events, how


def test_a_bare_open_tag_matched_by_case_folding_keeps_the_text_after_it() -> None:
    """Python's case-insensitive match takes a dotless `ı` for `i`.

    The bare open tag then still ends at its own `>`, so the text after the
    element's close tag is shown rather than swallowed with the element.
    """
    text = "Before.\n<artıfact>body</artifact>\nAfter."
    for how, chunking in _chunkings(text, [text]):
        assert scan(chunking) == (
            "Before.\n\nAfter.",
            [{"type": "error", "id": None, "reason": "malformed"}],
        ), how
