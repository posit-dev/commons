"""The model's saved text as the chat showed it.

While an answer streams, the agent turns the model's citation and document
markup into what the chat shows, and adds the provenance marker. A saved
conversation keeps the model's own words, so anything that shows one again
applies the same projection here.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from shinychat._history_client import TurnDict

from .._agent import Agent
from .._citation_scan import CitationScanner
from .._provenance import derive_provenance_tag, extra_tag, provenance_aside

__all__ = ["displayed_group", "model_turns"]

# Where a projected text keeps the model's own words.
_MODEL_TEXT = "commons_model_text"

# Text the chat hides. chatlas replaces an empty text with a placeholder.
_HIDDEN = "<system-instruction></system-instruction>"


def displayed_group(client: Agent, group: Sequence[TurnDict]) -> list[TurnDict]:
    """One message's serialized turns, with its text as the chat showed it.

    Verified citations become asides, documents become links, and other
    reserved markup, such as a marker the model wrote itself, is dropped. An
    answer ends with its provenance marker.
    """
    store = client._artifacts

    def on_artifact(event: dict[str, Any]) -> str:
        if event.get("type") != "close" or store is None:
            return ""
        return store.saved_link_html(event["id"], event["body"])

    turns: list[TurnDict] = []
    texts: list[dict[str, Any]] = []
    tags = []
    verified = False
    for turn in group:
        contents: list[Any] = []
        for content in turn.get("contents") or []:
            kind = content.get("content_type")
            if kind == "tool_result":
                tag = extra_tag(content.get("extra"))
                if tag is not None:
                    tags.append(tag)
            elif kind == "text" and turn.get("role") == "assistant":
                scanner = CitationScanner(client._corpus, on_artifact=on_artifact)
                shown = scanner.feed(content["text"]) + scanner.finish()
                verified = verified or scanner.any_verified
                content = {**content, "text": shown, _MODEL_TEXT: content["text"]}
                texts.append(content)
            contents.append(content)
        projected = turn.copy()
        projected["contents"] = contents
        turns.append(projected)

    # An exchange that stopped before the model answered showed no marker.
    if texts and turns[-1].get("role") == "assistant" and not client._trusted_only:
        texts[-1]["text"] += provenance_aside(derive_provenance_tag(tags, verified))
    for content in texts:
        if not content["text"].strip():
            content["text"] = _HIDDEN
    return turns


def model_turns(turns: Sequence[TurnDict]) -> list[TurnDict]:
    """Turns from ``displayed_group()``, with the model's own words put back."""
    restored: list[TurnDict] = []
    for turn in turns:
        contents: list[Any] = []
        for content in turn.get("contents") or []:
            if isinstance(content, dict) and _MODEL_TEXT in content:
                content = {**content, "text": content[_MODEL_TEXT]}
                del content[_MODEL_TEXT]
            contents.append(content)
        own = turn.copy()
        if "contents" in turn:
            own["contents"] = contents
        restored.append(own)
    return restored
