"""Saves a conversation as the messages the user saw."""

from __future__ import annotations

import re
from typing import Any

import shinychat
from chatlas.types import ContentText
from shinychat._history_client import TurnDict, TurnsAdapter
from shinychat._history_types import ConversationRecord

from .._agent import Agent
from .._reminders import is_reminder_text
from ._assets import commons_chat_dependency
from ._display import displayed_group, model_turns

__all__ = ["save_as_shown"]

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

    def __init__(self, client: Any, agent: Agent) -> None:
        super().__init__(client)
        self._agent = agent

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
        so they and the hidden turn share a group. shinychat saves a message's
        display from its group, so the text is as the chat showed it, next to
        the model's own words for ``set_turns_json()``.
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
        return [displayed_group(self._agent, group) for group in merged]

    def set_turns_json(self, turns: list[TurnDict]) -> None:
        """Give the agent saved turns, in the model's own words."""
        super().set_turns_json(model_turns(turns))


def save_as_shown(chat: shinychat.Chat, agent: Agent) -> None:
    """Save ``chat``'s history as the messages the user saw.

    Without this, shinychat would show a turn of nothing but reminders as a
    message from the user, count it when finding a message to edit, and show
    the citation and document markup the model wrote.
    """
    controller = chat.history._controller
    if controller is None or chat.client is None:
        return
    adapter = _VisibleTurns(chat.client, agent)
    # shinychat restores a page load through the adapter it started with.
    controller.adapter.set_turns_json = adapter.set_turns_json
    controller.adapter = adapter
    replay_ui = controller.replay_ui

    async def replay_with_current_icons(record: ConversationRecord) -> None:
        _use_current_icons(record)
        await replay_ui(record)

    controller.replay_ui = replay_with_current_icons


# The asset version in the URL of an aside's icon, or of the icon in a
# citation's title.
_ICON_BASE = re.compile(
    r"""((?:<shiny-aside label="[^"]*" icon|"""
    r"""<span class="commons-citation-title"><img src)"""
    r"""="[^"]*?)commons-chat-[0-9.]+/figs/"""
)


def _use_current_icons(record: ConversationRecord) -> None:
    """Point a conversation's icons at the assets this app serves.

    An icon's URL names the assets' version, and a saved conversation can
    outlive the version that streamed it.
    """
    dep = commons_chat_dependency()
    current = f"{dep.name}-{dep.version}/figs/"
    for id in record.path_node_ids():
        node = record.nodes[id]
        node.ui = [
            _replace_icon_base(message, current)
            if message.get("role") == "assistant"
            else message
            for message in node.ui or []
        ] or node.ui


def _replace_icon_base(value: Any, current: str) -> Any:
    if isinstance(value, str):
        return _ICON_BASE.sub(rf"\g<1>{current}", value)
    if isinstance(value, dict):
        return {k: _replace_icon_base(v, current) for k, v in value.items()}
    if isinstance(value, list):
        return [_replace_icon_base(v, current) for v in value]
    return value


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
