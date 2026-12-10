"""The documents an agent writes: saved, knitted, edited, and fixed by the model.

A document the model writes must reach the user as a saved, rendered version,
and errors in its code must go back to the model so it fixes them before the
answer ends. These tests run the real chat loop with a scripted provider, real
document sessions, and a real Commons over DuckDB.
"""

from __future__ import annotations

import os
import warnings
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from chatlas import AssistantTurn, Chat, UserTurn
from chatlas.types import ContentToolRequest, ContentToolResult

from commons import Agent, Commons, data_source
from commons._artifact_store import (
    ARTIFACT_FOLLOWUP_LIMIT,
    ArtifactStore,
    turns_artifact_values,
)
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
    from commons._artifact_store import artifact_select_event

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


def restored_text(events: list[dict[str, Any]]) -> str:
    (restore,) = [e for e in events if e["type"] == "restore"]
    return "".join(p["html"] for p in restore["pieces"])


def test_a_dropped_rewrite_gives_the_view_back_to_the_version_before_it() -> None:
    store, events, scan = rewrite_store()

    scan({"type": "error", "id": "notes", "reason": "unclosed"})

    # The view gets the version's pieces whole, not the rewrite's, and is not
    # told to switch documents.
    shown = restored_text(events)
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

    shown = restored_text(events)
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

    assert "Hello." in restored_text(events)
    assert [e["type"] for e in events][-2:] == ["restore", "rejected"]
    # The reason stays on view until a new version replaces it.
    from commons._artifact_store import artifact_failure

    artifact = store.get("notes")
    assert artifact is not None
    assert "format" in artifact_failure(artifact)
    store.close()


def test_a_new_version_clears_why_a_rewrite_was_refused() -> None:
    from commons._artifact_store import artifact_failure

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
    from commons._artifact_store import artifact_failure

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
    store = ArtifactStore(lambda m, a: None)
    committed = store.commit("notes", "Notes", "---\ntitle: Notes\n---\n\nHello.\n")
    assert not isinstance(committed, str)
    artifact = store.artifacts["notes"]
    version_run = artifact.run
    scan = store.scan_handler()

    scan({"type": "open", "id": "notes", "title": "Notes"})
    scan({"type": "error", "id": "notes", "reason": "unclosed"})

    assert artifact.run is version_run
    committed.rendered.result(timeout=60)
    assert artifact.status == "ready"
    store.close()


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
    monkeypatch.setattr("commons._artifact_store.write_artifact_dir", drop_then_fail)
    committed = store.commit("notes", "Notes", "---\ntitle: Notes\n---\n\nHello.\n")
    assert not isinstance(committed, str)
    committed.rendered.result(timeout=60)

    kinds = [e["type"] for e in events]
    assert "restore" in kinds
    after = events[kinds.index("restore") + 1 :]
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
        "commons._artifact_store.write_artifact_dir", drop_reset_then_fail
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
