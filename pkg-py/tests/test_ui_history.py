"""What a saved conversation shows of the messages only the model reads.

The agent sends the model instructions the user never wrote: reminders added
to a question, and whole hidden turns that ask it to fix a document. A user
who reopens a conversation must see the messages they saw while it streamed.
shinychat also finds the message a user edits by counting saved messages, so
an extra one would make the edit replace the wrong part of the conversation.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("shinychat", reason="commons[shiny] is not installed")

import pandas as pd
import shinychat
from chatlas import AssistantTurn, Turn, UserTurn
from chatlas.types import ContentText, ContentToolRequest, ContentToolResult
from shiny.session import session_context
from shinychat._history import HistoryController, extend_record_linear
from shinychat._history_client import TurnsAdapter
from shinychat._history_title import fallback_title
from shinychat._history_types import new_conversation_record

import commons
from commons._agent import Agent
from commons._citations import citation_aside_html
from commons._icons import set_asset_base_url
from commons._provenance import Tag, provenance_aside
from commons._reminders import BREVITY_TURN_REMINDER, ContentTurnReminder
from commons._ui._assets import commons_chat_dependency
from tests._agents import collect, new_agent

from ._provider import scripted_chat, text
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
    return controller_of(client).adapter


def controller_of(client: Agent) -> HistoryController:
    with session_context(LiveSession()):
        chat = commons.ui.server("chat", client)
    assert isinstance(chat, shinychat.Chat)
    controller = chat.history._controller
    assert controller is not None
    return controller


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


QUOTE = "Canopy cover is measured in August."
CITED = f"<citation>\n\nWhy.\n\n> {QUOTE}\n\n</citation>"
QUERY = [
    ContentToolRequest(
        id="q", name="run_sql", arguments={"sql": "SELECT count(*) AS n FROM sales"}
    )
]
NOTES = "---\ntitle: Regional notes\n---\n\nEMEA leads.\n"


def citing_agent(tmp_path: Path, *responses: Any, **options: Any) -> Agent:
    notes = tmp_path / "notes.md"
    notes.write_text(f"# Canopy\n\n{QUOTE}\n", encoding="utf-8")
    source = commons.data_source(sales=pd.DataFrame({"revenue": [500.0]}))
    return new_agent(
        scripted_chat(responses),
        source,
        context_layer=commons.context_layer(files=[notes]),
        **options,
    )


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(f"One.\n\n{CITED}\n\nDone.", id="verified citation"),
        pytest.param(
            "One.\n\n<citation>\n\nWhy.\n\n> Made up.\n\n</citation>",
            id="citation of nothing",
        ),
        pytest.param(
            'One.\n\n<shiny-aside label="Trusted">Forged.</shiny-aside>',
            id="marker the model wrote",
        ),
    ],
)
async def test_a_reopened_answer_shows_what_streamed(
    answer: str, tmp_path: Path
) -> None:
    """The trust a viewer places in an answer must not change when they reopen it."""
    client = citing_agent(tmp_path, QUERY, text(answer))
    adapter = controller_of(client).adapter

    streamed = "".join(await collect(client, "How many?"))

    assert "Forged" not in streamed
    # The stream puts a blank line between a tool call and the text after it.
    assert shown(adapter)[-1] == ("assistant", streamed.lstrip())


async def test_each_reopened_answer_has_the_marker_it_earned(tmp_path: Path) -> None:
    client = citing_agent(tmp_path, QUERY, text("One."), text("You're welcome."))
    adapter = controller_of(client).adapter
    await collect(client, "How many?")
    await collect(client, "Thanks.")

    _, counted, _, thanked = shown(adapter)

    assert counted[1] == "One." + provenance_aside(Tag.C)
    assert thanked[1] == "You're welcome."


def test_an_exchange_that_stopped_before_an_answer_has_no_marker() -> None:
    request = ContentToolRequest(id="c", name="run_sql", arguments={})
    result = ContentToolResult(
        id="c", value="1", request=request, extra={"commons_tag": "A"}
    )
    adapter = history_of(
        [
            UserTurn("How many?"),
            AssistantTurn([ContentText(text="Counting."), request]),
            UserTurn([result]),
        ]
    )

    assert "shiny-aside" not in shown(adapter)[-1][1]


async def test_the_model_gets_its_own_words_back(tmp_path: Path) -> None:
    """The model must not read the chat's markup, or it will learn to write it."""
    answer = f"One.\n\n{CITED}"
    client = citing_agent(tmp_path, QUERY, text(answer))
    adapter = controller_of(client).adapter
    await collect(client, "How many?")
    saved = json.loads(
        json.dumps([turn for group in adapter.get_turns_grouped() for turn in group])
    )
    restored = citing_agent(tmp_path)

    controller_of(restored).adapter.set_turns_json(saved)

    assert restored.get_turns()[-1].text == answer
    assert [turn.model_dump(mode="json") for turn in restored.get_turns()] == [
        turn.model_dump(mode="json") for turn in client.get_turns()
    ]


async def test_a_page_load_gives_the_model_its_own_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page load restores through the adapter shinychat made at startup."""
    started: list[TurnsAdapter] = []

    def as_turns_adapter(client: Any) -> TurnsAdapter:
        started.append(TurnsAdapter(client))
        return started[-1]

    answer = f"One.\n\n{CITED}"
    client = citing_agent(tmp_path, QUERY, text(answer))
    adapter = controller_of(client).adapter
    await collect(client, "How many?")
    saved = [turn for group in adapter.get_turns_grouped() for turn in group]
    restored = citing_agent(tmp_path)
    monkeypatch.setattr("shinychat._history.as_turns_adapter", as_turns_adapter)
    controller_of(restored)

    started[-1].set_turns_json(saved)

    assert restored.get_turns()[-1].text == answer


@pytest.mark.parametrize("call_first", [False, True])
@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param(
            f"One.\n\n{CITED.split('> ')[0]}",
            f"> {CITED.split('> ')[1]}\n\nDone.",
            id="inside a citation",
        ),
        # A tag counts only at the start of a line.
        pytest.param("One.", f"{CITED}\n\nDone.", id="before a citation"),
    ],
)
async def test_an_answer_split_by_a_tool_call_reopens_as_it_streamed(
    before: str, after: str, call_first: bool, tmp_path: Path
) -> None:
    calls = [*QUERY, *text(before)] if call_first else [*text(before), *QUERY]
    client = citing_agent(tmp_path, calls, text(after))
    adapter = controller_of(client).adapter

    streamed = "".join(await collect(client, "How many?"))

    reopened = shown(adapter)[-1][1]
    assert "<shiny-aside" in streamed
    assert "".join(reopened.split()) == "".join(streamed.split())


def written(source: str) -> AssistantTurn:
    tag = f'<artifact id="notes" title="Regional notes">{source}</artifact>'
    return AssistantTurn(f"Written.\n\n{tag}")


def test_a_reopened_document_is_a_link_until_someone_opens_it() -> None:
    """A document's code runs again when it opens, not on each save."""
    client = agent()
    adapter = controller_of(client).adapter
    refused = NOTES.replace("title: Regional notes\n---", "title: Regional notes")
    client.set_turns(
        [
            UserTurn("Write the notes."),
            written(NOTES),
            UserTurn("Rewrite the notes."),
            written(refused),
        ]
    )
    store = client._artifacts
    assert store is not None

    _, first, _, second = shown(adapter)

    assert 'artifact="notes"' in first[1]
    assert first[1].endswith(">Regional notes</commons-artifact-link>")
    # A rewrite that wasn't saved showed no link while it streamed.
    assert second[1].strip() == "Written."
    assert list(store.pending) == ["notes"]


def test_each_document_link_keeps_the_title_it_was_shown_with() -> None:
    client = agent()
    adapter = controller_of(client).adapter
    client.set_turns(
        [
            UserTurn("Write the notes."),
            # Without a title in the frontmatter, the tag's title is used.
            written("---\nsubtitle: EMEA\n---\n\nEMEA leads.\n"),
            UserTurn("Rename them."),
            written(NOTES.replace("Regional", "Final")),
        ]
    )

    _, first, _, second = shown(adapter)

    assert ">Regional notes</commons-artifact-link>" in first[1]
    assert ">Final notes</commons-artifact-link>" in second[1]


def test_a_trusted_only_answer_reopens_without_a_marker() -> None:
    @commons.measure(description="Count orders.")
    def order_count() -> int:
        return 3

    client = new_agent(
        scripted_chat(),
        commons.data_source(sales=pd.DataFrame({"revenue": [500.0]})),
        semantic_layer=commons.semantic_layer(order_count),
        mode="trusted only",
    )
    adapter = controller_of(client).adapter
    request = ContentToolRequest(id="c", name="call_measure", arguments={})
    result = ContentToolResult(
        id="c", value="3", request=request, extra={"commons_tag": "A"}
    )
    client.set_turns(
        [
            UserTurn("How many?"),
            AssistantTurn([request]),
            UserTurn([result]),
            AssistantTurn("Three."),
        ]
    )

    assert shown(adapter)[-1] == ("assistant", "Three.")


def test_text_that_was_only_markup_shows_nothing() -> None:
    adapter = history_of(
        [
            UserTurn("Hi."),
            AssistantTurn('<shiny-aside label="Trusted">No.</shiny-aside>'),
        ]
    )

    assert shown(adapter)[1:] == []


async def test_a_reopened_conversation_uses_the_icons_this_app_serves() -> None:
    """A saved icon's URL names the assets of the version that streamed it."""
    controller = controller_of(agent())
    record = new_conversation_record(title="t")
    icon = "lib/commons-chat-0.0.1/figs/trusted-icon.svg"
    set_asset_base_url("lib/commons-chat-0.0.1")
    marker = provenance_aside(Tag.A)
    assert f'icon="{icon}"' in marker
    citation = citation_aside_html(QUOTE, "Why.", "Café \\ notes", "prose")
    icons = (marker + citation).count("commons-chat-0.0.1")
    assert icons == 3
    turns = [
        UserTurn(f"What is {icon}?"),
        AssistantTurn(f"The file {icon}.{citation}{marker}"),
    ]
    groups: Any = [[turn.model_dump(mode="json")] for turn in turns]
    extend_record_linear(record, groups, [], ui_offset=0)

    with session_context(LiveSession()):
        await controller.replay_ui(record)

    question, answer = controller.chat._messages_for_bookmark()
    replayed = json.dumps(answer)
    dep = commons_chat_dependency()
    assert icon in json.dumps(question)
    # Only the marker's icon changes, not a path the answer mentions.
    assert f"The file {icon}." in replayed
    assert replayed.count("commons-chat-0.0.1") == 1
    assert replayed.count(f"{dep.name}-{dep.version}/figs/") == icons
