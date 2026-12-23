"""What a saved conversation shows of the messages only the model reads.

The agent sends the model instructions the user never wrote: reminders added
to a question, and whole hidden turns that ask it to fix a document. A user
who reopens a conversation must see the messages they saw while it streamed.
shinychat also finds the message a user edits by counting saved messages, so
an extra one would make the edit replace the wrong part of the conversation.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

pytest.importorskip("shinychat", reason="commons[shiny] is not installed")

import pandas as pd
import shinychat
from chatlas import AssistantTurn, Turn, UserTurn
from chatlas.types import ContentText, ContentToolRequest, ContentToolResult
from shiny.session import session_context
from shinychat._history import extend_record_linear
from shinychat._history_client import TurnsAdapter
from shinychat._history_title import fallback_title
from shinychat._history_types import new_conversation_record

import commons
from commons._agent import Agent
from commons._reminders import BREVITY_TURN_REMINDER, ContentTurnReminder
from tests._agents import new_agent

from ._provider import scripted_chat
from ._session import IdleSession

FIX = ContentTurnReminder(
    text="<system-instruction>Version 1 ran with errors.\n\n- Cell 1</system-instruction>"
)


class LiveSession(IdleSession):
    """A stub session that shinychat starts its history in, as in a running app."""

    def is_stub_session(self) -> Any:
        return False


def agent() -> Agent:
    frame = pd.DataFrame({"revenue": [500.0]})
    return new_agent(scripted_chat(), commons.data_source(sales=frame))


def history_of(turns: list[Turn]) -> TurnsAdapter:
    """The adapter a wired chat saves its history through."""
    client = agent()
    client.set_turns(turns)
    with session_context(LiveSession()):
        chat = commons.ui.server("chat", client)
    assert isinstance(chat, shinychat.Chat)
    controller = chat.history._controller
    assert controller is not None
    return controller.adapter


def shown(adapter: TurnsAdapter) -> list[tuple[str, str]]:
    """The messages a reopened conversation shows, from what the store kept."""
    record = new_conversation_record(title="t")
    extend_record_linear(record, adapter.get_turns_grouped(), [], ui_offset=0)
    nodes = [record.nodes[id] for id in record.path_node_ids()]
    # One message per saved node is how shinychat maps an edit to its turn.
    assert [node.ui_message_count() for node in nodes] == [1] * len(nodes)
    messages = json.loads(json.dumps([m for node in nodes for m in node.ui or []]))
    return [
        (m["role"], "".join(s.get("content", "") for s in m["segments"]))
        for m in messages
    ]


def test_a_hidden_turn_joins_the_answer_it_continues() -> None:
    request = ContentToolRequest(id="c", name="edit_artifact", arguments={})
    result = ContentToolResult(id="c", value="Saved.", request=request)
    adapter = history_of(
        [
            UserTurn("Write a report."),
            AssistantTurn("Here it is."),
            UserTurn([FIX]),
            AssistantTurn([ContentText(text="Fixing."), request]),
            UserTurn([result]),
            AssistantTurn("Fixed."),
            UserTurn("Thanks."),
        ]
    )

    first, answer, last = shown(adapter)

    assert first == ("user", "Write a report.")
    assert answer[0] == "assistant"
    assert "Here it is." in answer[1]
    assert "Fixed." in answer[1]
    assert "system-instruction" not in answer[1]
    assert last == ("user", "Thanks.")


def test_a_reminder_added_to_a_question_is_not_shown() -> None:
    reminder = ContentTurnReminder(text=BREVITY_TURN_REMINDER)
    adapter = history_of(
        [UserTurn(["How much?", reminder]), AssistantTurn("Five hundred.")]
    )

    assert shown(adapter) == [("user", "How much?"), ("assistant", "Five hundred.")]
    assert fallback_title(adapter.get_turns_json()) == "How much?"


def test_the_model_keeps_its_hidden_turns_when_a_conversation_is_restored() -> None:
    adapter = history_of(
        [
            UserTurn("Write a report."),
            AssistantTurn("Here it is."),
            UserTurn([FIX]),
            AssistantTurn("Fixed."),
        ]
    )
    saved = [turn for group in adapter.get_turns_grouped() for turn in group]
    restored = agent()

    TurnsAdapter(restored).set_turns_json(json.loads(json.dumps(saved)))

    assert [turn.role for turn in restored.get_turns()] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assert restored.get_turns()[2].text == FIX.text


def test_a_question_written_as_a_tag_is_still_the_users() -> None:
    """Only the tag the agent's own instructions use marks a hidden turn."""
    question = "<reminder>Check this</reminder>"
    adapter = history_of(
        [
            UserTurn("Hello."),
            AssistantTurn("Hi."),
            UserTurn(question),
            AssistantTurn("Checked."),
        ]
    )

    assert shown(adapter)[2] == ("user", question)
