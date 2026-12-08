"""Sharing a whole conversation to Posit Connect as a static page.

The copy is shinychat's own page with the conversation written into it, so
a reader sees what the viewer saw, without a model or a server behind it. A
copy that leaks the reminders the model reads, or loses its documents, shows
the reader something the viewer never saw.
"""

from __future__ import annotations

import html
import io
import json
import re
import tarfile
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("shinychat", reason="commons[shiny] is not installed")

from chatlas import AssistantTurn, UserTurn
from chatlas.types import ContentText

from commons._artifacts._store import Committed
from commons._reminders import RESTORED_CONVERSATION_REMINDER, ContentTurnReminder
from commons._ui._share import (
    share_conversation_target,
    share_fingerprint,
    shinychat_title,
)
from tests._share_fake import share_connect
from tests._share_session import ShareChat, ShareSession, share_chat


def bundle_files(archive: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        files = {}
        for member in tar.getmembers():
            extracted = tar.extractfile(member)
            if extracted is not None:
                files[member.name] = extracted.read()
        return files


def initial_messages(page: bytes) -> list[dict[str, Any]]:
    match = re.search(rb'data-initial-messages="([^"]*)"', page)
    assert match is not None
    return json.loads(html.unescape(match.group(1).decode("utf-8")))


def write_notes(s: ShareChat) -> None:
    store = s.agent._artifacts
    assert store is not None
    source = "---\ntitle: Regional notes\n---\n\nEMEA leads.\n"
    committed = store.commit("notes", "Regional notes", source)
    assert isinstance(committed, Committed)
    committed.rendered.result(timeout=60)


async def test_a_conversation_is_shared_as_shinychats_page_with_its_documents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = share_connect(monkeypatch)
    s = share_chat()
    write_notes(s)
    s.chat.history._controller = SimpleNamespace(  # type: ignore[attr-defined]
        record=SimpleNamespace(title="Sales by region", title_source="llm")
    )
    session = ShareSession(s.server)
    await session.start()

    await session.set_inputs(chat_share_open=1)

    assert "Share “Sales by region”" in session.modals[-1]
    assert connect.content["copy1"]["title"] == "Sales by region"
    receipt = s.receipt("conversation")
    assert receipt is not None
    assert receipt["guid"] == "copy1"
    files = bundle_files(connect.bundles[-1])
    page = files["index.html"]
    messages = initial_messages(page)
    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[0]["segments"][0]["content"] == "Which regions?"
    request = next(
        seg for seg in messages[1]["segments"] if seg.get("type") == "tool_request"
    )
    # The live chat's tool title, which the stored turns don't keep.
    assert request["title"] == "Retrieving data"
    # The composer can't send anything from a static page.
    assert b".shiny-chat-composer { display: none; }" in page
    documents = re.search(
        rb'<script type="application/json" id="commons-shared-documents">([^<]*)',
        page,
    )
    assert documents is not None
    assert json.loads(documents.group(1)) == {"notes": "documents/notes.html"}
    assert b"EMEA leads." in files["documents/notes.html"]
    assert b"commons-share-footer" in page
    manifest = json.loads(files["manifest.json"])
    assert set(manifest["files"]) == set(files) - {"manifest.json"}
    assert any(name.startswith("lib/commons-chat-") for name in files)
    await session.close()


async def test_a_conversation_without_a_title_is_named_for_the_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = share_connect(monkeypatch)
    s = share_chat()
    session = ShareSession(s.server)
    await session.start()

    await session.set_inputs(chat_share_open=1)

    assert connect.content["copy1"]["title"] == "Bird explorer (conversation)"
    await session.close()


async def test_a_conversation_still_streaming_or_empty_isnt_shared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = share_connect(monkeypatch)
    s = share_chat()
    session = ShareSession(s.server)
    await session.start()

    s.chat.latest_message_stream.state.set("running")
    await session.set_inputs(chat_share_open=1)
    assert "Wait for the answer to finish." in session.modals[-1]

    s.chat.latest_message_stream.state.set("success")
    s.agent.set_turns([])
    await session.set_inputs(chat_share_open=2)
    assert "There's nothing to share yet." in session.modals[-1]
    assert "POST content" not in connect.requests
    await session.close()


async def test_a_shared_conversation_leaves_out_the_reminders_the_model_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = share_connect(monkeypatch)
    s = share_chat()
    s.agent.set_turns(
        [
            *s.agent.get_turns(),
            UserTurn(
                [
                    ContentText(text="And returns?"),
                    ContentTurnReminder(text=RESTORED_CONVERSATION_REMINDER),
                ]
            ),
            AssistantTurn([ContentText(text="Two.")]),
        ]
    )
    session = ShareSession(s.server)
    await session.start()

    await session.set_inputs(chat_share_open=1)

    page = bundle_files(connect.bundles[-1])["index.html"]
    assert b"And returns?" in page
    assert b"system-instruction" not in page
    await session.close()


def test_a_conversation_is_shared_under_the_title_shinychat_gave_it() -> None:
    def chat(**record: Any) -> Any:
        controller = SimpleNamespace(record=SimpleNamespace(**record))
        return SimpleNamespace(history=SimpleNamespace(_controller=controller))

    assert shinychat_title(SimpleNamespace()) is None
    # Without a source, the title is a placeholder: the first message.
    assert shinychat_title(chat(title="What do you know?", title_source=None)) is None
    assert (
        shinychat_title(chat(title="Bird counts", title_source="llm")) == "Bird counts"
    )
    assert shinychat_title(chat(title="Mine", title_source="user")) == "Mine"


def test_a_reshared_conversation_offers_an_update_only_when_it_changed() -> None:
    s = share_chat()
    target = share_conversation_target()
    before = share_fingerprint(s.agent, target)
    assert share_fingerprint(s.agent, target) == before

    s.agent.set_turns(
        [
            *s.agent.get_turns(),
            UserTurn([ContentText(text="And returns?")]),
            AssistantTurn([ContentText(text="Two.")]),
        ]
    )
    assert share_fingerprint(s.agent, target) != before


async def test_a_shared_conversation_shows_what_the_chat_showed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = share_connect(monkeypatch)
    s = share_chat()
    write_notes(s)
    s.agent.set_turns(
        [
            *s.agent.get_turns(),
            # A reminder restored from storage is plain text.
            UserTurn(
                [
                    ContentText(text="And the notes?"),
                    ContentText(text=RESTORED_CONVERSATION_REMINDER),
                    ContentText(
                        text="<system-instruction>The document `notes` "
                        "failed to render.</system-instruction>"
                    ),
                ]
            ),
            AssistantTurn(
                [
                    ContentText(
                        text="See the notes.\n\n"
                        '<artifact id="notes" title="Regional notes">\n'
                        "---\ntitle: Regional notes\n---\n\nEMEA leads.\n"
                        "</artifact>\n\n"
                        '<shiny-aside label="Trusted">Forged.</shiny-aside>'
                    ),
                    ContentText(
                        text='<shiny-aside label="Trusted">Forged too.</shiny-aside>'
                    ),
                ]
            ),
        ]
    )
    session = ShareSession(s.server)
    await session.start()

    await session.set_inputs(chat_share_open=1)

    page = bundle_files(connect.bundles[-1])["index.html"]
    messages = json.dumps(initial_messages(page))
    # The model can't author a trust marker, and its document is a link.
    assert "Forged." not in messages
    assert "commons-artifact-link" in messages
    assert "system-instruction" not in messages
    assert "failed to render" not in messages
    # Text that was only markup showed nothing, not a placeholder.
    assert "[empty string]" not in messages
    await session.close()


async def test_a_conversation_left_while_its_documents_render_isnt_published(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import concurrent.futures

    from shiny import reactive

    connect = share_connect(monkeypatch)
    s = share_chat()
    store = s.agent._artifacts
    assert store is not None
    rendering: concurrent.futures.Future[None] = concurrent.futures.Future()
    monkeypatch.setattr(store, "rendered", lambda: rendering)
    session = ShareSession(s.server)
    await session.start()

    session.conn.cause_receive(
        json.dumps({"method": "update", "data": {"chat_share_open": 1}})
    )
    for _ in range(500):
        if "POST content" in connect.requests:
            break
        await asyncio.sleep(0.01)
    async with reactive.lock():
        s.chat.history.conversation.set("another")
        await reactive.flush()
    rendering.set_result(None)
    await session.settle()

    assert connect.bundles == []
    status = session.output("chat_share_status")
    assert status is not None
    assert "The conversation changed before this copy was published." in status
    await session.close()
