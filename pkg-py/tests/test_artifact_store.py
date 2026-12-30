"""The documents an agent writes: saved, knitted, edited, and fixed by the model.

A document the model writes must reach the user as a saved, rendered version,
and errors in its code must go back to the model so it fixes them before the
answer ends. These tests run the real chat loop with a scripted provider, real
document sessions, and a real Commons over DuckDB.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import warnings
from collections.abc import AsyncIterator
from itertools import pairwise
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from chatlas import AssistantTurn, Chat, StreamController, UserTurn
from chatlas.types import Content, ContentToolRequest, ContentToolResult

from commons import Agent, Commons, data_source
from commons._artifacts._store import (
    ARTIFACT_FOLLOWUP_LIMIT,
    ArtifactStore,
    turns_artifact_values,
)
from commons._citation_scan import CitationScanner
from commons._execution._sandbox import protection_mode
from commons._reminders import ContentTurnReminder

from ._provider import ScriptedProvider, collect, scripted_chat, text
from ._shared import load_shared_fixture

try:
    _PROTECTION = protection_mode()
except RuntimeError:
    _PROTECTION = None

pytestmark = pytest.mark.skipif(
    _PROTECTION is None or os.name != "posix",
    reason="this host cannot sandbox the worker",
)

DROPPED: dict[str, Any] = load_shared_fixture("artifact-dropped")
TITLES: dict[str, Any] = load_shared_fixture("artifact-title")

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


class DroppedProvider(ScriptedProvider):
    """Streams its scripted answer, then loses the connection."""

    async def chat_perform_async(self, **kwargs: Any) -> AsyncIterator[Content]:  # type: ignore[override]
        chunks = await super().chat_perform_async(**kwargs)

        async def dropped() -> AsyncIterator[Content]:
            async for chunk in chunks:
                yield chunk
            await asyncio.sleep(2)
            raise ConnectionError("connection reset")

        return dropped()


def restored_store() -> ArtifactStore:
    store = ArtifactStore(lambda m, a: None)
    store.restore({"notes": {"title": "Notes", "sources": [DROPPED["saved"]]}})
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
    assert (report / "_quarto.yml").is_file()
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


@pytest.mark.parametrize("content", ["text", "all"])
async def test_a_document_right_after_a_tool_call_is_saved(
    sales_commons: Commons, content: Any
) -> None:
    """The text before a tool call often has no newline, and a tag must start a line."""
    call = ContentToolRequest(
        id="call-1", name="run_sql", arguments={"sql": "SELECT 1 AS n"}
    )
    client = scripted_chat([[*text("I will look first."), call], text(CLEAN)])
    agent = Agent(client, sales_commons)

    chunks = await collect(await agent.stream_async("Write a report.", content=content))
    shown = "".join(c for c in chunks if isinstance(c, str))

    assert store_of(agent).ids() == ["sales"]
    assert "<artifact" not in shown
    assert "<commons-artifact-link" in shown


async def test_a_provider_error_mid_document_stops_its_run(
    sales_commons: Commons,
) -> None:
    """Otherwise the document's session keeps running and its view waits forever."""
    # A cell deaf to the interrupt takes seconds to close.
    deaf = (
        "import signal, time\nsignal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        "time.sleep(50)\n```\nMore"
    )
    half = CLEAN.split("len(")[0] + deaf
    agent = Agent(Chat(provider=DroppedProvider([text(half)])), sales_commons)
    store = store_of(agent)
    events: list[dict[str, Any]] = []
    store.listener = events.append

    ticks: list[float] = []

    async def tick() -> None:
        while True:
            ticks.append(time.monotonic())
            await asyncio.sleep(0.05)

    ticking = asyncio.ensure_future(tick())
    with pytest.raises(ConnectionError):
        await collect(await agent.stream_async("Write a report."))
    ticks.append(time.monotonic())
    ticking.cancel()

    # Other sessions share this loop, so closing the document can't block it.
    assert max(b - a for a, b in pairwise(ticks)) < 1
    assert store._streams == {}
    assert events[-1]["type"] == "error"
    assert events[-1]["reason"] == "unclosed"
    (reminder,) = store.reminders
    assert "was never closed" in reminder


async def test_stopping_the_answer_interrupts_an_edit(sales_commons: Commons) -> None:
    """The stop button must not wait for a slow cell, in this call or the next one."""
    slow = ContentToolRequest(
        id="call-1",
        name="edit_artifact",
        arguments={
            "id": "sales",
            "old_string": "len(commons.run_sql('SELECT * FROM sales'))",
            "new_string": "import time; time.sleep(50)",
        },
    )
    second = slow.model_copy(
        update={
            "id": "call-2",
            "arguments": {
                "id": "sales",
                "old_string": "time.sleep(50)",
                "new_string": "time.sleep(51)",
            },
        }
    )
    client = scripted_chat([text(CLEAN), [slow, second]])
    agent = Agent(client, sales_commons)
    await collect(await agent.stream_async("Write a report."))
    store = store_of(agent)
    controller = StreamController()
    loop = asyncio.get_running_loop()

    def stop_once_editing(event: dict[str, Any]) -> None:
        if event["type"] == "version" and event["version"] == 2:
            loop.call_later(1, controller.cancel)

    store.listener = stop_once_editing
    stream = await agent.stream_async("Change it.", controller=controller)
    await asyncio.wait_for(collect(stream), timeout=20)

    artifact = store.get("sales")
    assert artifact is not None
    # Each edit is saved, and its document says why the cell has no result.
    assert len(artifact.versions) == 3
    assert artifact.status == "ready"
    assert artifact.errors == ["Cell 1: the run was stopped."]


async def test_a_prose_edit_runs_a_stopped_cell_again() -> None:
    """Reusing the stopped result would leave the cell broken for good."""
    store = ArtifactStore(lambda m, a: None)
    source = "```{python}\nimport time; time.sleep(3); 6 * 7\n```\n\nOld.\n"
    store.restore({"notes": {"title": "Notes", "sources": [source]}})
    stopped = store.edit("notes", "Old.", "New.")
    await asyncio.sleep(1)
    store.stop_edits()
    assert "the run was stopped" in str(stopped.result(30).value)

    result = store.edit("notes", "New.", "Newer.").result(30)

    assert result.value == "Saved version 3 of `notes`."
    store.close()


async def test_giving_up_on_an_edit_is_not_an_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = restored_store()
    edit = asyncio.ensure_future(
        asyncio.wrap_future(store.edit("notes", "Saved.", "`{python} 6 * 7`"))
    )
    await asyncio.sleep(0)
    edit.cancel()
    with caplog.at_level(logging.ERROR, logger="concurrent.futures"):
        await asyncio.to_thread(store.rendered().result, 30)

    assert caplog.records == []
    store.close()


async def test_a_refused_document_goes_back_to_the_model(
    sales_commons: Commons,
) -> None:
    """A tag whose frontmatter is refused saves nothing, so the model must be told."""
    refused = (
        '<artifact id="sales" title="Sales">\n---\ntitle: Sales\n'
        "filters: [x.lua]\n---\n\nBody.\n</artifact>"
    )
    client = scripted_chat([text(refused), text("Ok.")])
    agent = Agent(client, sales_commons)

    await collect(await agent.stream_async("Write a report."))

    (reminder,) = reminders_in(provider_of(client).requests[1][-1])
    assert "The document `sales` was not saved" in reminder
    assert store_of(agent).get("sales") is None


async def test_streamed_fixes_stop_at_the_followup_limit(
    sales_commons: Commons,
) -> None:
    """A model that never fixes its document must not loop forever."""
    client = scripted_chat([text(BROKEN)] * (ARTIFACT_FOLLOWUP_LIMIT + 3))
    agent = Agent(client, sales_commons)

    await collect(await agent.stream_async("Write a report."))

    assert len(provider_of(client).requests) == ARTIFACT_FOLLOWUP_LIMIT + 1


def test_chat_saves_the_documents_in_its_reply(sales_commons: Commons) -> None:
    client = scripted_chat([text(CLEAN)])
    agent = Agent(client, sales_commons)

    agent.chat("Write a report.", echo="none")

    artifact = store_of(agent).get("sales")
    assert artifact is not None
    assert artifact.errors == []
    assert any("<pre><code>2\n</code></pre>" in piece for piece in artifact.html)


@pytest.mark.parametrize("case", DROPPED["cases"], ids=lambda case: case["name"])
def test_chat_reports_a_document_it_did_not_save(
    sales_commons: Commons, case: dict[str, Any]
) -> None:
    """Without a word to anyone, the document would just be gone."""
    client = scripted_chat([text(case["reply"]), text("Ok.")])
    agent = Agent(client, sales_commons)

    with pytest.warns(UserWarning, match="not saved"):
        agent.chat("Notes?", echo="none")

    (reminder,) = reminders_in(provider_of(client).requests[1][-1])
    assert case["reminder"] in reminder


def test_chat_sends_a_document_with_errors_back_to_the_model(
    sales_commons: Commons,
) -> None:
    """Outside a stream, errors in a document still reach the model in a hidden turn."""
    client = scripted_chat([text(BROKEN), text("Fixed.")])
    agent = Agent(client, sales_commons)

    with pytest.warns(UserWarning, match="ran with errors"):
        agent.chat("Write a report.", echo="none")

    (reminder,) = reminders_in(provider_of(client).requests[1][-1])
    assert "Version 1 of the document `sales` ran with errors" in reminder
    assert "NameError" in reminder


def test_chat_fixes_stop_at_the_followup_limit(sales_commons: Commons) -> None:
    """A model that never fixes its document must not loop forever."""
    client = scripted_chat([text(BROKEN)] * (ARTIFACT_FOLLOWUP_LIMIT + 3))
    agent = Agent(client, sales_commons)

    with pytest.warns(UserWarning, match="ran with errors"):
        agent.chat("Write a report.", echo="none")

    assert len(provider_of(client).requests) == ARTIFACT_FOLLOWUP_LIMIT + 1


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


@pytest.mark.parametrize("case", DROPPED["cases"], ids=lambda case: case["name"])
def test_a_restored_document_survives_a_dropped_rewrite(case: dict[str, Any]) -> None:
    """The saved version must still open when nothing replaced it."""
    store = restored_store()
    scanner = CitationScanner([], on_artifact=store.scan_handler())
    scanner.feed(case["reply"])
    scanner.finish()

    (reminder,) = store.reminders
    assert case["reminder"] in reminder
    assert store.values() == {
        "notes": {"title": "Notes", "sources": [DROPPED["saved"]]}
    }
    artifact = store.get("notes")
    assert artifact is not None
    store.rendered().result(timeout=60)
    assert artifact.status == "ready"
    assert any("Saved." in piece for piece in artifact.html)
    store.close()


def test_keeping_earlier_turns_drops_documents_written_later(
    sales_commons: Commons,
) -> None:
    """Editing a message must not leave documents from the replies it replaced."""
    agent = Agent(scripted_chat([text(CLEAN)]), sales_commons)
    agent.chat("Write a report.", echo="none")
    assert store_of(agent).get("sales") is not None

    agent.set_turns(agent.get_turns()[:1])

    store = store_of(agent)
    assert store.get("sales") is None
    assert store.ids() == []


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


def test_a_version_that_cannot_be_written_says_so() -> None:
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
    # Opening the document again keeps the notice.
    from commons._artifacts._store import artifact_select_event

    artifact = store.get("notes")
    assert artifact is not None
    assert "could not be saved to disk" in artifact_select_event(artifact)["error"]

    result = store.edit("notes", "Hello", "Goodbye").result(timeout=60)
    assert str(result.value).startswith("Saved version 2 of `notes`.")
    assert "could not be written" in str(result.value)
    store.close()


def test_editing_a_missing_document_names_the_ones_that_exist() -> None:
    """The model needs the real ids to retry an edit aimed at the wrong one."""
    store = ArtifactStore(lambda m, a: None)
    committed = store.commit("notes", "Notes", "---\ntitle: Notes\n---\n\nHello.\n")
    assert not isinstance(committed, str)
    committed.rendered.result(timeout=60)

    with pytest.raises(ValueError, match="'notes'"):
        store.edit("missing", "Hello", "Goodbye")
    store.close()


@pytest.mark.parametrize("id", ["/tmp/escape", "../escape", "a/../../b", "Sales"])
def test_a_restored_id_that_is_not_a_document_id_is_skipped(id: str) -> None:
    """A restored id names a directory, so one that could leave the store's root is dropped."""
    store = ArtifactStore(lambda m, a: None)

    store.restore(
        {
            id: {"title": "T", "sources": ["Body.\n"]},
            "ok": {"title": "T", "sources": ["Body.\n"]},
        }
    )

    assert list(store.pending) == ["ok"]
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


def rewrite_store() -> tuple[ArtifactStore, list[dict[str, Any]], Any]:
    """A store with a rendered version of `notes` and a rewrite streaming."""
    store = ArtifactStore(lambda m, a: None)
    events: list[dict[str, Any]] = []
    store.listener = events.append
    committed = store.commit("notes", "Notes", "---\ntitle: Notes\n---\n\nHello.\n")
    assert not isinstance(committed, str)
    committed.rendered.result(timeout=60)
    scan = store.scan_handler()
    scan({"type": "open", "id": "notes", "title": "Notes"})
    scan({"type": "delta", "id": "notes", "text": "---\ntitle: Notes\n---\n\nBye.\n"})
    store._streams["notes"].run.update(store._streams["notes"].source, complete=False)
    events.clear()
    return store, events, scan


def view_text(events: list[dict[str, Any]]) -> str:
    """The document's HTML after a view has applied ``events`` in order."""
    pieces: dict[int, str] = {}
    for event in events:
        if event["type"] in ("open", "select", "refresh"):
            pieces = {}
        if "pieces" in event:
            pieces.update({p["index"]: p["html"] for p in event["pieces"]})
            pieces = {i: h for i, h in pieces.items() if i < event["count"]}
    return "".join(pieces[i] for i in sorted(pieces))


def refreshed_text(events: list[dict[str, Any]]) -> str:
    (refresh,) = [e for e in events if e["type"] == "refresh"]
    return "".join(p["html"] for p in refresh["pieces"])


def test_a_dropped_rewrite_gives_the_view_back_to_the_version_before_it() -> None:
    store, events, scan = rewrite_store()

    scan({"type": "error", "id": "notes", "reason": "unclosed"})

    # The view gets the version's pieces whole, not the rewrite's, and is not
    # told to switch documents.
    shown = refreshed_text(events)
    assert "Hello." in shown
    assert "Bye." not in shown
    assert store.streaming_run("notes") is None
    store.close()


def test_a_second_opening_of_a_rewrite_still_gives_the_view_back_to_the_version() -> (
    None
):
    store = ArtifactStore(lambda m, a: None)
    events: list[dict[str, Any]] = []
    store.listener = events.append
    committed = store.commit("notes", "Notes", "---\ntitle: Notes\n---\n\nHello.\n")
    assert not isinstance(committed, str)
    committed.rendered.result(timeout=60)
    artifact = store.artifacts["notes"]
    version_run = artifact.run
    scan = store.scan_handler()

    # The tag opens twice before it drops, so the second stream replaces the
    # first rather than the version.
    scan({"type": "open", "id": "notes", "title": "Notes"})
    scan({"type": "open", "id": "notes", "title": "Notes"})
    scan({"type": "delta", "id": "notes", "text": "---\ntitle: Notes\n---\n\nBye.\n"})
    store._streams["notes"].run.update(store._streams["notes"].source, complete=False)
    events.clear()
    scan({"type": "error", "id": "notes", "reason": "unclosed"})

    shown = refreshed_text(events)
    assert "Hello." in shown
    assert "Bye." not in shown
    assert artifact.run is version_run
    store.close()


def test_a_rejected_rewrite_gives_the_view_back_and_says_why() -> None:
    store, events, scan = rewrite_store()

    scan(
        {
            "type": "close",
            "id": "notes",
            "title": "Notes",
            "body": "---\nformat: pdf\n---\n\nBye.\n",
        }
    )

    assert "Hello." in refreshed_text(events)
    assert [e["type"] for e in events][-2:] == ["refresh", "rejected"]
    # The reason stays on view until a new version replaces it.
    from commons._artifacts._store import artifact_failure

    artifact = store.get("notes")
    assert artifact is not None
    assert "format" in artifact_failure(artifact)
    store.close()


def test_a_new_version_clears_why_a_rewrite_was_refused() -> None:
    from commons._artifacts._store import artifact_failure

    store, events, scan = rewrite_store()
    scan(
        {
            "type": "close",
            "id": "notes",
            "title": "Notes",
            "body": "---\nformat: pdf\n---\n\nBye.\n",
        }
    )
    events.clear()

    committed = store.commit("notes", "Notes", "---\ntitle: Notes\n---\n\nHi.\n")
    assert not isinstance(committed, str)
    committed.rendered.result(timeout=60)

    # The refusal was about a rewrite the new version replaces.
    artifact = store.get("notes")
    assert artifact is not None
    assert artifact_failure(artifact) == ""
    statuses = [e for e in events if e["type"] == "status"]
    assert statuses
    assert statuses[-1].get("error") is None
    store.close()


def test_whoever_waits_on_a_version_hears_back_when_settling_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ArtifactStore(lambda m, a: None)

    def broken(*args: Any) -> str:
        raise RuntimeError("settling broke")

    monkeypatch.setattr(store, "_settle", broken)
    committed = store.commit("notes", "Notes", "---\ntitle: Notes\n---\n\nHello.\n")
    assert not isinstance(committed, str)

    # A chat turn and an edit both wait on this, so it must settle.
    outcome = committed.rendered.result(timeout=60)
    assert outcome.write_error == "settling broke"
    store.close()


def test_a_refused_rewrite_of_a_version_not_on_disk_shows_both_reasons() -> None:
    from commons._artifacts._store import artifact_failure

    store = ArtifactStore(lambda m, a: None)
    events: list[dict[str, Any]] = []
    store.listener = events.append
    (store.root / "notes").write_text("in the way")
    committed = store.commit("notes", "Notes", "---\ntitle: Notes\n---\n\nHello.\n")
    assert not isinstance(committed, str)
    committed.rendered.result(timeout=60)
    scan = store.scan_handler()

    scan({"type": "open", "id": "notes", "title": "Notes"})
    scan(
        {
            "type": "close",
            "id": "notes",
            "title": "Notes",
            "body": "---\nformat: pdf\n---\n\nBye.\n",
        }
    )

    artifact = store.get("notes")
    assert artifact is not None
    failure = artifact_failure(artifact)
    assert "could not be saved to disk" in failure
    assert "format" in failure
    # The last word the view gets says both.
    assert events[-1]["type"] == "rejected"
    assert events[-1]["error"] == failure
    store.close()


def test_a_version_still_rendering_when_its_rewrite_drops_finishes_on_view() -> None:
    """The version's run sends only what changes, so the view needs the rest first."""
    store = ArtifactStore(lambda m, a: None)
    events: list[dict[str, Any]] = []
    store.listener = events.append
    committed = store.commit(
        "notes",
        "Notes",
        "Hello.\n\n```{python}\nimport time; time.sleep(2); 6 * 7\n```\n",
    )
    assert not isinstance(committed, str)
    artifact = store.artifacts["notes"]
    scan = store.scan_handler()

    scan({"type": "open", "id": "notes", "title": "Notes"})
    assert artifact.status == "running"
    scan({"type": "error", "id": "notes", "reason": "unclosed"})
    committed.rendered.result(timeout=60)

    kinds = [e["type"] for e in events]
    after = events[kinds.index("refresh") + 1 :]
    assert any("42" in p["html"] for e in after for p in e.get("pieces", []))
    assert [e["status"] for e in after if e["type"] == "status"][-1] == "ready"
    assert view_text(events) == "".join(artifact.html)
    store.close()


def test_a_refused_rewrite_of_a_version_that_did_not_render_shows_both_reasons() -> (
    None
):
    """The user must learn the rewrite was refused even when nothing rendered before it."""
    from commons._artifacts._store import Artifact, artifact_failure

    artifact = Artifact("n", "N", errors=["It did not run."], notice="It was refused.")

    assert artifact_failure(artifact) == "It did not run. It was refused."


def test_a_disk_failure_reaches_the_view_a_dropped_rewrite_gave_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ArtifactStore(lambda m, a: None)
    events: list[dict[str, Any]] = []
    store.listener = events.append
    scan = store.scan_handler()
    settle = store._settle

    def open_then_settle(*args: Any) -> str:
        # A rewrite is on view when the version finishes rendering.
        scan({"type": "open", "id": "notes", "title": "Notes"})
        return settle(*args)

    def drop_then_fail(*args: Any) -> None:
        # The rewrite drops while the version's files are written.
        scan({"type": "error", "id": "notes", "reason": "unclosed"})
        raise OSError("disk full")

    monkeypatch.setattr(store, "_settle", open_then_settle)
    monkeypatch.setattr("commons._artifacts._store.write_artifact_dir", drop_then_fail)
    committed = store.commit("notes", "Notes", "---\ntitle: Notes\n---\n\nHello.\n")
    assert not isinstance(committed, str)
    committed.rendered.result(timeout=60)

    kinds = [e["type"] for e in events]
    assert "refresh" in kinds
    after = events[kinds.index("refresh") + 1 :]
    statuses = [e for e in after if e["type"] == "status"]
    assert statuses
    assert "disk full" in statuses[-1]["error"]
    store.close()


def test_a_version_written_after_a_reset_says_nothing_to_the_new_conversation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ArtifactStore(lambda m, a: None)
    events: list[dict[str, Any]] = []
    store.listener = events.append
    scan = store.scan_handler()
    settle = store._settle

    def open_then_settle(*args: Any) -> str:
        scan({"type": "open", "id": "notes", "title": "Notes"})
        return settle(*args)

    def drop_reset_then_fail(*args: Any) -> None:
        scan({"type": "error", "id": "notes", "reason": "unclosed"})
        store.reset()
        events.clear()
        raise OSError("disk full")

    monkeypatch.setattr(store, "_settle", open_then_settle)
    monkeypatch.setattr(
        "commons._artifacts._store.write_artifact_dir", drop_reset_then_fail
    )
    committed = store.commit("notes", "Notes", "---\ntitle: Notes\n---\n\nHello.\n")
    assert not isinstance(committed, str)
    committed.rendered.result(timeout=60)

    assert events == []
    store.close()


def test_a_broken_view_does_not_stop_a_version_even_where_warnings_are_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = ArtifactStore(lambda m, a: None)

    def broken(event: dict[str, Any]) -> None:
        raise RuntimeError("the view is gone")

    store.listener = broken
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        committed = store.commit("notes", "Notes", "---\ntitle: Notes\n---\n\nHello.\n")
        assert not isinstance(committed, str)
        committed.rendered.result(timeout=60)

    artifact = store.get("notes")
    assert artifact is not None
    assert artifact.status == "ready"
    assert "A document event was not shown" in caplog.text
    store.close()


def test_a_refused_rewrite_leaves_an_edit_that_took_the_view_alone() -> None:
    store, events, scan = rewrite_store()
    store.edit("notes", "Hello", "Hi").result(timeout=60)
    events.clear()

    scan(
        {
            "type": "close",
            "id": "notes",
            "title": "Notes",
            "body": "---\nformat: pdf\n---\n\nBye.\n",
        }
    )

    # The view shows the edit, which is fine; only the model hears why.
    assert events == []
    assert any("format" in r.text for r in store.take_reminders())
    store.close()


def test_a_dropped_rewrite_leaves_an_edit_that_took_the_view_alone() -> None:
    store, events, scan = rewrite_store()
    store.edit("notes", "Hello", "Hi").result(timeout=60)
    events.clear()

    scan({"type": "error", "id": "notes", "reason": "unclosed"})

    assert events == []
    assert any("never closed" in r.text for r in store.take_reminders())
    store.close()


def test_an_edit_made_while_a_rewrite_streams_takes_the_view() -> None:
    store, _, _ = rewrite_store()

    store.edit("notes", "Hello", "Hi").result(timeout=60)

    # Opening the document shows the edit, not the unsaved rewrite.
    assert store.streaming_run("notes") is None
    store.close()


def test_the_title_fixture_has_cases() -> None:
    assert TITLES["cases"]


@pytest.mark.parametrize("case", TITLES["cases"], ids=lambda case: case["name"])
def test_a_document_is_headed_by_its_title(case: dict[str, Any]) -> None:
    """The id is a slug the user should not see, in the view or the saved page."""
    from commons._artifacts._store import artifact_select_event

    store = ArtifactStore(lambda m, a: None)
    events: list[dict[str, Any]] = []
    store.listener = events.append
    scanner = CitationScanner([], on_artifact=store.scan_handler())
    heading = f"<h1>{case['title']}</h1>"

    scanner.feed(case["reply"])
    stream = store._streams[case["id"]]
    stream.run.update(stream.source, complete=False)
    assert heading in view_text(events)
    # Opening it from a link meanwhile titles the drawer the same way.
    select = artifact_select_event(store.artifacts[case["id"]], stream.run)
    assert select["title"] == case["title"]

    scanner.feed("</artifact>")
    store.settled().result(timeout=60)
    assert heading in view_text(events)
    report = store.root / case["id"] / "v1" / "report.html"
    assert heading in report.read_text(encoding="utf-8")
    store.close()


@pytest.mark.parametrize(
    ("last", "reason"),
    [
        ({"type": "error", "id": "notes", "reason": "unclosed"}, "error"),
        (
            {
                "type": "close",
                "id": "notes",
                "title": "Notes",
                "body": "---\nformat: pdf\n---\n\nHello.\n",
            },
            "rejected",
        ),
    ],
    ids=["dropped", "refused"],
)
def test_a_first_document_that_was_not_saved_stays_on_view(
    last: dict[str, Any], reason: str
) -> None:
    """There is no saved version to show, so clearing the view would take away
    the only copy of what the user was reading."""
    store = ArtifactStore(lambda m, a: None)
    events: list[dict[str, Any]] = []
    store.listener = events.append
    scan = store.scan_handler()
    scan({"type": "open", "id": "notes", "title": "Notes"})
    scan({"type": "delta", "id": "notes", "text": "Hello.\n\n"})
    store._streams["notes"].run.update("Hello.\n\n", complete=False)
    assert "Hello." in view_text(events)

    scan(last)

    assert "Hello." in view_text(events)
    assert events[-1]["type"] == reason
    assert store.get("notes") is None
    store.close()


@pytest.mark.parametrize("case", DROPPED["cases"], ids=lambda case: case["name"])
def test_a_restored_document_is_shown_again_when_its_rewrite_is_not_saved(
    case: dict[str, Any],
) -> None:
    """Its saved version has not rendered in this session, so it renders now
    rather than leaving the view empty."""
    store = restored_store()
    events: list[dict[str, Any]] = []
    store.listener = events.append
    scanner = CitationScanner([], on_artifact=store.scan_handler())

    scanner.feed(case["reply"])
    scanner.finish()
    store.rendered().result(timeout=60)

    if "Bad Id" in case["reply"]:
        # A malformed tag names no document, so none was on view.
        assert events[0]["type"] == "error"
        store.close()
        return
    assert "Saved." in view_text(events)
    kinds = [e["type"] for e in events]
    # The view may show another document by now, which a version would replace.
    assert "version" not in kinds
    # A refresh clears the view's notice, so the reason has to follow it.
    reason = max(i for i, k in enumerate(kinds) if k in ("error", "rejected"))
    assert kinds.index("refresh") < reason
    assert store.values()["notes"]["sources"] == [DROPPED["saved"]]
    store.close()


def test_a_rewrite_finished_after_an_edit_took_the_view_is_shown_whole() -> None:
    """While the edit is on view the rewrite sends nothing, so the view has
    none of the pieces the rewrite finished meanwhile."""
    store, events, scan = rewrite_store()
    store.edit("notes", "Hello", "Hi").result(timeout=60)
    more = "\nSecond.\n\nThird.\n"
    scan({"type": "delta", "id": "notes", "text": more})
    stream = store._streams["notes"]
    stream.run.update(stream.source, complete=False)

    scan({"type": "close", "id": "notes", "title": "Notes", "body": stream.source})
    store.rendered().result(timeout=60)

    artifact = store.get("notes")
    assert artifact is not None
    assert "Second." in "".join(artifact.html)
    assert view_text(events) == "".join(artifact.html)
    store.close()


def test_the_view_says_why_an_edit_was_refused() -> None:
    store, events, scan = rewrite_store()
    scan({"type": "error", "id": "notes", "reason": "unclosed"})
    events.clear()

    with pytest.raises(ValueError, match="format"):
        store.edit("notes", "title: Notes", "format: pdf")

    # The version on view is still the right one, so nothing replaces it.
    (event,) = events
    assert event["type"] == "rejected"
    assert "format" in event["error"]
    store.close()


def test_a_refused_edits_reason_outlasts_the_version_still_rendering() -> None:
    """A version can finish after an edit to it was refused, and the user still
    needs to know that the edit is not in what they see."""
    from commons._artifacts._store import artifact_select_event

    store = ArtifactStore(lambda m, a: None)
    events: list[dict[str, Any]] = []
    store.listener = events.append
    source = "---\ntitle: Notes\n---\n\n```{python}\nimport time; time.sleep(2)\n```\n"
    committed = store.commit("notes", "Notes", source)
    assert not isinstance(committed, str)

    with pytest.raises(ValueError, match="format"):
        store.edit("notes", "title: Notes", "format: pdf")
    assert store.artifacts["notes"].status == "running"
    committed.rendered.result(timeout=60)

    status = [e for e in events if e["type"] == "status"][-1]
    assert status["status"] == "ready"
    assert "format" in status["error"]
    # Opening the document again shows it too.
    assert "format" in artifact_select_event(store.artifacts["notes"])["error"]
    store.close()


def test_a_refused_edit_of_a_version_not_on_disk_shows_both_reasons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refusal must not hide that the version on view was never saved."""

    def fail(*args: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("commons._artifacts._store.write_artifact_dir", fail)
    store = ArtifactStore(lambda m, a: None)
    events: list[dict[str, Any]] = []
    store.listener = events.append
    committed = store.commit("notes", "Notes", "---\ntitle: Notes\n---\n\nHello.\n")
    assert not isinstance(committed, str)
    committed.rendered.result(timeout=60)

    with pytest.raises(ValueError, match="format"):
        store.edit("notes", "title: Notes", "format: pdf")

    assert events[-1]["type"] == "rejected"
    assert "disk full" in events[-1]["error"]
    assert "format" in events[-1]["error"]
    store.close()
