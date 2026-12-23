"""Leaves the messages only the model reads out of a saved conversation."""

from __future__ import annotations

from typing import Any

import shinychat
from chatlas.types import ContentText
from shinychat._history_client import TurnDict, TurnsAdapter

from .._reminders import is_reminder_text

__all__ = ["hide_reminders"]

_show_text = shinychat.message_content.dispatch(ContentText)


@shinychat.message_content.register
def _(message: ContentText) -> Any:
    # shinychat rebuilds a saved conversation from serialized turns, where a
    # reminder is plain text.
    if is_reminder_text(message.text):
        message = ContentText.model_construct(text="")
    return _show_text(message)


class _VisibleTurns(TurnsAdapter):
    """Groups an agent's turns into the messages the user saw."""

    def get_turns_json(self) -> list[TurnDict]:
        """The turns without reminders. shinychat titles conversations from these."""
        turns: list[TurnDict] = []
        for turn in super().get_turns_json():
            contents = turn.get("contents") or []
            kept = [c for c in contents if not _is_reminder(c)]
            if kept or not contents:
                visible = turn.copy()
                visible["contents"] = kept
                turns.append(visible)
        return turns

    def get_turns_grouped(self) -> list[list[TurnDict]]:
        """Every turn, in one group per message shown.

        The replies on either side of a hidden turn streamed as one message,
        so they and the hidden turn share a group.
        """
        # The base class groups what get_turns_json() returns, and the saved
        # conversation needs the reminders too.
        groups = TurnsAdapter(self._client).get_turns_grouped()
        merged: list[list[TurnDict]] = []
        joins = False
        for group in groups:
            hidden = _is_hidden(group[0])
            if merged and (hidden or joins):
                merged[-1].extend(group)
            else:
                merged.append(list(group))
            joins = hidden
        return merged


def hide_reminders(chat: shinychat.Chat) -> None:
    """Save ``chat``'s history as the messages the user saw.

    Without this, shinychat would show a turn of nothing but reminders as a
    message from the user, and count it when finding a message to edit.
    """
    controller = chat.history._controller
    if controller is not None and chat.client is not None:
        controller.adapter = _VisibleTurns(chat.client)


def _is_reminder(content: Any) -> bool:
    return (
        isinstance(content, dict)
        and content.get("content_type") == "text"
        and is_reminder_text(str(content.get("text", "")))
    )


def _is_hidden(turn: TurnDict) -> bool:
    contents = turn.get("contents") or []
    return (
        turn.get("role") == "user"
        and bool(contents)
        and all(_is_reminder(c) for c in contents)
    )
