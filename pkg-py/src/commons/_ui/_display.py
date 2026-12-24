"""The model's saved text as the chat showed it.

While an answer streams, the agent turns the model's citation and document
markup into what the chat shows, and adds the provenance marker. A saved
conversation keeps the model's own words, so anything that shows one again
applies the same projection here.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from shinychat._history_client import TurnDict, is_tool_result_turn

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
        return store.saved_link_html(event["id"], event["title"], event["body"])

    turns: list[TurnDict] = []
    texts: list[dict[str, Any]] = []
    tags = []
    # One scanner reads the whole message, with the same breaks as the live
    # stream, because markup can start in one text and end in another.
    scanner = CitationScanner(client._corpus, on_artifact=on_artifact)
    text_open = False
    for turn in group:
        # A hidden turn, which asks the model to continue its answer.
        if texts and turn.get("role") == "user" and not is_tool_result_turn(turn):
            texts[-1]["text"] += scanner.finish() + scanner.feed("\n\n")
            text_open = False
        calls = False
        contents: list[Any] = []
        for content in turn.get("contents") or []:
            kind = content.get("content_type")
            if kind == "tool_result":
                tag = extra_tag(content.get("extra"))
                if tag is not None:
                    tags.append(tag)
            elif kind == "tool_request":
                calls = True
            elif kind == "text" and turn.get("role") == "assistant":
                own = content["text"]
                content = {**content, "text": scanner.feed(own), _MODEL_TEXT: own}
                texts.append(content)
                text_open = True
            contents.append(content)
        # chatlas streams a turn's tool calls after all of its text.
        if calls and text_open:
            texts[-1]["text"] += scanner.feed("\n\n")
            text_open = False
        projected = turn.copy()
        projected["contents"] = contents
        turns.append(projected)
    if texts:
        texts[-1]["text"] += scanner.finish()

    # An exchange that stopped before the model answered showed no marker.
    if texts and turns[-1].get("role") == "assistant" and not client._trusted_only:
        texts[-1]["text"] += provenance_aside(
            derive_provenance_tag(tags, scanner.any_verified)
        )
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
