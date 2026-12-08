"""The documents an agent writes: saved, knitted, edited, and fixed by the model.

A document the model writes must reach the user as a saved, rendered version,
and errors in its code must go back to the model so it fixes them before the
answer ends. These tests run the real chat loop with a scripted provider, real
document sessions, and a real Commons over DuckDB.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from chatlas import AssistantTurn, Chat, UserTurn
from chatlas.types import ContentToolRequest, ContentToolResult

from commons import Agent, Commons, data_source
from commons._artifacts._store import ArtifactStore, turns_artifact_values
from commons._execution._sandbox import protection_mode
from commons._reminders import ContentTurnReminder

from ._provider import ScriptedProvider, collect, scripted_chat, text

try:
    _PROTECTION = protection_mode()
except RuntimeError:
    _PROTECTION = None

pytestmark = pytest.mark.skipif(
    _PROTECTION is None or os.name != "posix",
    reason="this host cannot sandbox the worker",
)

DICTIONARY = """
name: retail sales
tables:
  - name: sales
    description: One row per order line.
    columns:
      - name: revenue
        type: number(quantity)
      - name: region
        type: enum
        values: [Americas, EMEA]
"""

BROKEN = (
    '<artifact id="sales" title="Sales">\n---\ntitle: Sales\n---\n\n'
    "```{python}\nundefined_name\n```\n</artifact>"
)

CLEAN = (
    '<artifact id="sales" title="Sales">\n---\ntitle: Sales\n---\n\n'
    "```{python}\nlen(commons.run_sql('SELECT * FROM sales'))\n```\n</artifact>"
)


@pytest.fixture
def sales_commons(tmp_path: Path) -> Commons:
    dictionary = tmp_path / "data-dict.yaml"
    dictionary.write_text(DICTIONARY, encoding="utf-8")
    frame = pd.DataFrame({"revenue": [500.0, 900.0], "region": ["EMEA", "Americas"]})
    return Commons(
        data_sources={"sales_db": data_source(sales=frame, dictionary=dictionary)}
    )


def provider_of(chat: Chat) -> ScriptedProvider:
    provider = chat.provider
    assert isinstance(provider, ScriptedProvider)
    return provider


def store_of(agent: Agent) -> ArtifactStore:
    store = agent._artifacts
    assert store is not None
    return store


def reminders_in(turn: Any) -> list[str]:
    return [c.text for c in turn.contents if isinstance(c, ContentTurnReminder)]


async def test_a_streamed_document_with_errors_goes_back_to_the_model(
    sales_commons: Commons,
) -> None:
    client = scripted_chat(
        [text("Here it is.\n\n", BROKEN[:40], BROKEN[40:], "\n\nDone."), text("Fixed.")]
    )
    agent = Agent(client, sales_commons)

    chunks = await collect(await agent.stream_async("Write a report."))
    shown = "".join(c for c in chunks if isinstance(c, str))

    assert (
        '<commons-artifact-link artifact="sales">Sales</commons-artifact-link>' in shown
    )
    assert "undefined_name" not in shown
    assert "Fixed." in shown
    # The hidden turn carried the errors, and the user never saw them.
    followup = provider_of(client).requests[1][-1]
    (reminder,) = reminders_in(followup)
    assert "Version 1 of the document `sales` ran with errors" in reminder
    assert "NameError" in reminder
    artifact = store_of(agent).get("sales")
    assert artifact is not None
    report = artifact.versions[-1].dir
    assert report is not None
    assert (report / "report.qmd").read_text().startswith("---\ntitle: Sales\n---")
    assert "commons-cell-error" in (report / "report.html").read_text()


async def test_edit_artifact_saves_and_renders_a_new_version(
    sales_commons: Commons,
) -> None:
    edit = ContentToolRequest(
        id="call-1",
        name="edit_artifact",
        arguments={
            "id": "sales",
            "old_string": "len(commons.run_sql('SELECT * FROM sales'))",
            "new_string": "6 * 7",
        },
    )
    client = scripted_chat([[*text(CLEAN), edit], text("Updated.")])
    agent = Agent(client, sales_commons)

    await collect(await agent.stream_async("Write a report, then change it."))

    results = [
        c
        for turn in agent.get_turns()
        for c in turn.contents
        if isinstance(c, ContentToolResult)
    ]
    assert [r.value for r in results] == ["Saved version 2 of `sales`."]
    artifact = store_of(agent).get("sales")
    assert artifact is not None
    assert len(artifact.versions) == 2
    assert any("42" in piece for piece in artifact.html)


async def test_an_unclosed_document_is_reported_to_the_model(
    sales_commons: Commons,
) -> None:
    client = scripted_chat([text('<artifact id="notes">\nNever closed.'), text("Ok.")])
    agent = Agent(client, sales_commons)

    shown = "".join(
        c
        for c in await collect(await agent.stream_async("Notes?"))
        if isinstance(c, str)
    )

    assert "Never closed" not in shown
    (reminder,) = reminders_in(provider_of(client).requests[1][-1])
    assert "was never closed with `</artifact>`" in reminder


def test_chat_saves_the_documents_in_its_reply(
    sales_commons: Commons, capsys: pytest.CaptureFixture[str]
) -> None:
    client = scripted_chat([text(CLEAN)])
    agent = Agent(client, sales_commons)

    agent.chat("Write a report.", echo="none")

    artifact = store_of(agent).get("sales")
    assert artifact is not None
    assert artifact.errors == []
    assert any("<pre><code>2\n</code></pre>" in piece for piece in artifact.html)


def test_documents_are_restored_from_the_turns_that_wrote_them(
    sales_commons: Commons,
) -> None:
    client = scripted_chat([text(CLEAN)])
    agent = Agent(client, sales_commons)
    agent.chat("Write a report.", echo="none")
    turns = agent.get_turns()

    fresh = Agent(scripted_chat(), sales_commons)
    fresh.set_turns(turns)

    store = store_of(fresh)
    assert list(store.pending) == ["sales"]
    artifact = store.get("sales")
    assert artifact is not None
    assert artifact.title == "Sales"
    store.rendered().result(timeout=60)
    assert artifact.status == "ready"


def test_a_saved_edit_is_replayed_when_documents_are_restored() -> None:
    source = "---\ntitle: Sales\n---\n\nOld text.\n"
    request = ContentToolRequest(
        id="call-1",
        name="edit_artifact",
        arguments={"id": "sales", "old_string": "Old", "new_string": "New"},
    )
    history = [
        UserTurn("Write it."),
        AssistantTurn([f'<artifact id="sales" title="Sales">\n{source}</artifact>']),
        AssistantTurn([request]),
        UserTurn(
            [ContentToolResult(value="Saved version 2 of `sales`.", request=request)]
        ),
    ]

    values = turns_artifact_values(history)

    assert values["sales"]["title"] == "Sales"
    assert [s.strip().splitlines()[-1] for s in values["sales"]["sources"]] == [
        "Old text.",
        "New text.",
    ]


def test_a_version_that_cannot_be_written_says_so(sales_commons: Commons) -> None:
    store = ArtifactStore(lambda m, a: None)
    # A file where the document's directory should go makes every write fail.
    (store.root / "notes").write_text("in the way")

    events: list[dict[str, Any]] = []
    store.listener = events.append

    committed = store.commit("notes", "Notes", "---\ntitle: Notes\n---\n\nHello.\n")

    assert not isinstance(committed, str)
    outcome = committed.rendered.result(timeout=60)
    # The model can't fix the disk, so this is no error in the document.
    assert outcome.errors == []
    assert outcome.write_error
    # The view stops waiting and tells the user.
    (status,) = [e for e in events if e["type"] == "status"]
    assert status["status"] == "ready"
    assert "could not be saved to disk" in status["error"]

    result = store.edit("notes", "Hello", "Goodbye").result(timeout=60)
    assert str(result.value).startswith("Saved version 2 of `notes`.")
    assert "could not be written" in str(result.value)
    store.close()


def test_chat_names_each_versions_own_report(
    sales_commons: Commons, capsys: pytest.CaptureFixture[str]
) -> None:
    second = CLEAN.replace("SELECT *", "SELECT revenue")
    client = scripted_chat([text(CLEAN + "\n\n" + second)])
    agent = Agent(client, sales_commons)

    agent.chat("Write a report twice.", echo="text")

    printed = capsys.readouterr().out
    assert "sales/v1/report.html" in printed
    assert "sales/v2/report.html" in printed


def test_chat_says_when_a_document_could_not_be_written(
    sales_commons: Commons, capsys: pytest.CaptureFixture[str]
) -> None:
    client = scripted_chat([text(CLEAN)])
    agent = Agent(client, sales_commons)
    (store_of(agent).root / "sales").write_text("in the way")

    with pytest.warns(UserWarning, match="could not be written"):
        agent.chat("Write a report.", echo="text")

    # No report exists to point to.
    assert "report.html" not in capsys.readouterr().out
