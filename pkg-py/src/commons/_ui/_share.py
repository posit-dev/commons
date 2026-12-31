"""Sharing a conversation, document, plot, or table to Posit Connect.

A viewer publishes a read-only copy as themselves, so sharing is offered only
on Connect, with a Visitor API Key integration that can publish, to viewers
whose role can publish. The copy is remembered with the conversation, so
sharing again reuses it. The Connect calls block, so they run in threads, and
what they change reaches the dialog through the reactive lock.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import tempfile
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import shinychat
from chatlas.types import ContentText, ContentToolRequest
from htmltools import (
    HTML,
    HTMLDependency,
    HTMLDocument,
    Tag,
    TagChild,
    TagList,
    div,
    span,
    tags,
)
from shiny import reactive, render, ui
from shiny.session import Session, session_context

from .._artifacts._document import ArtifactInvalid, parse_artifact_document
from .._citation_scan import CitationScanner
from .._connect import ConnectClient, is_connect_runtime
from .._connect_share import (
    ShareError,
    app_access,
    app_info,
    app_people,
    delete_content,
    grant,
    permissions,
    principal,
    revoke,
    search_principals,
    set_access,
    share_audience,
    share_deploy,
    share_error_message,
    share_open,
    user_principal,
    visitor_role,
)
from .._reminders import (
    BREVITY_TURN_REMINDER,
    RESTORED_CONVERSATION_REMINDER,
    ContentTurnReminder,
)
from .._share import (
    bundle_archive,
    share_fallback_title,
    share_footer_html,
    share_title,
    truncate_title,
    write_document_bundle,
    write_document_page,
    write_output_bundle,
    write_static_manifest,
)
from .._share_code import share_output_find
from ._assets import commons_chat_dependency, commons_share_dependency
from ._theme import theme

__all__ = [
    "SHINYCHAT_TOOLBAR_SELECTOR",
    "ShareIds",
    "ShareReceipts",
    "ShareTarget",
    "share_access_note",
    "share_conversation_target",
    "share_copy_button",
    "share_filter_people",
    "share_fingerprint",
    "share_icon",
    "share_people_ui",
    "share_results_ui",
    "share_server",
    "share_status_ui",
    "shared_messages_json",
    "shinychat_title",
    "write_conversation_bundle",
]

logger = logging.getLogger(__name__)

# This class is private to shinychat, which has no API for adding toolbar
# items. If shinychat changes it, the conversation's share button doesn't
# show, while documents, plots, and tables can still be shared.
SHINYCHAT_TOOLBAR_SELECTOR = ".shiny-chat-page-toolbar-global"

# Connect sends the viewer's session token with each request to the app.
_TOKEN_HEADER = "posit-connect-user-session-token"

_MOVED = "The conversation changed before this copy was published. Share it again."

# How long the people search waits for typing to pause.
_SEARCH_DELAY = 0.25

# App access types a copy can take as its own.
_OPEN_ACCESS = ("all", "logged_in")


def _access_choices(app_access: str | None) -> dict[str, str]:
    """General access a copy can have, given who can open the app."""
    choices = {"restricted": "Restricted"}
    if app_access in _OPEN_ACCESS or app_access is None:
        choices["app"] = "Anyone who can access this app"
    return choices


_ICONS = {
    "box-arrow-up": (
        '<path fill-rule="evenodd" d="M3.5 6a.5.5 0 0 0-.5.5v8a.5.5 0 0 0 .5.5h9a.5'
        ".5 0 0 0 .5-.5v-8a.5.5 0 0 0-.5-.5h-2a.5.5 0 0 1 0-1h2A1.5 1.5 0 0 1 14 6.5v"
        "8a1.5 1.5 0 0 1-1.5 1.5h-9A1.5 1.5 0 0 1 2 14.5v-8A1.5 1.5 0 0 1 3.5 5h2a.5."
        '5 0 0 1 0 1h-2z"></path><path fill-rule="evenodd" d="M7.646.146a.5.5 0 0 1 '
        ".708 0l3 3a.5.5 0 0 1-.708.708L8.5 1.707V10.5a.5.5 0 0 1-1 0V1.707L5.354 3."
        '854a.5.5 0 1 1-.708-.708l3-3z"></path>'
    ),
    "link-45deg": (
        '<path d="M4.715 6.542 3.343 7.914a3 3 0 1 0 4.243 4.243l1.828-1.829A3 3 0 0 '
        "0 8.586 5.5L8 6.086a1.002 1.002 0 0 0-.154.199 2 2 0 0 1 .861 3.337L6.88 11."
        '45a2 2 0 1 1-2.83-2.83l.793-.792a4.018 4.018 0 0 1-.128-1.287z"></path><path'
        ' d="M6.586 4.672A3 3 0 0 0 7.414 9.5l.775-.776a2 2 0 0 1-.896-3.346L9.12 3.5'
        "5a2 2 0 1 1 2.83 2.83l-.793.792c.112.42.155.855.128 1.287l1.372-1.372a3 3 0 "
        '1 0-4.243-4.243L6.586 4.672z"></path>'
    ),
    "people": (
        '<path d="M15 14s1 0 1-1-1-4-5-4-5 3-5 4 1 1 1 1h8Zm-7.978-1A.261.261 0 0 1 '
        "7 12.996c.001-.264.167-1.03.76-1.72C8.312 10.629 9.282 10 11 10c1.717 0 2.68"
        "7.63 3.24 1.276.593.69.758 1.457.76 1.72l-.008.002a.274.274 0 0 1-.014.002H7"
        ".022ZM11 7a2 2 0 1 0 0-4 2 2 0 0 0 0 4Zm3-2a3 3 0 1 1-6 0 3 3 0 0 1 6 0ZM6.93"
        "6 9.28a5.88 5.88 0 0 0-1.23-.247A7.35 7.35 0 0 0 5 9c-4 0-5 3-5 4 0 .667.333"
        " 1 1 1h4.216A2.238 2.238 0 0 1 5 13c0-1.01.377-2.042 1.09-2.904.243-.294.526"
        "-.569.846-.816ZM4.92 10A5.493 5.493 0 0 0 4 13H1c0-.26.164-1.03.76-1.724.545"
        "-.636 1.492-1.256 3.16-1.275ZM1.5 5.5a3 3 0 1 1 6 0 3 3 0 0 1-6 0Zm3-2a2 2 0"
        ' 1 0 0 4 2 2 0 0 0 0-4Z"></path>'
    ),
    "lock": (
        '<path d="M8 1a2 2 0 0 1 2 2v4H6V3a2 2 0 0 1 2-2zm3 6V3a3 3 0 0 0-6 0v4a2 2 '
        "0 0 0-2 2v5a2 2 0 0 0 2 2h6a2 2 0 0 0 2-2V9a2 2 0 0 0-2-2zM5 8h6a1 1 0 0 1 "
        '1 1v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V9a1 1 0 0 1 1-1z"></path>'
    ),
}


def _bs_icon(name: str) -> HTML:
    """One of the Bootstrap Icons the dialog uses, sized to its text."""
    return HTML(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16" '
        f'class="bi bi-{name}" style="height:1em;width:1em;fill:currentColor;'
        'vertical-align:-0.125em;" aria-hidden="true" role="img">'
        f"{_ICONS[name]}</svg>"
    )


def share_icon() -> HTML:
    return _bs_icon("box-arrow-up")


@dataclass(frozen=True)
class ShareIds:
    """The inputs and outputs of one chat's share dialog, before namespacing."""

    open: str
    document: str
    output: str
    search: str
    add: str
    remove: str
    access: str
    copy: str
    done: str
    update: str
    people: str
    results: str
    note: str
    link: str
    status: str

    @classmethod
    def for_chat(cls, id: str) -> ShareIds:
        names = [f.name for f in cls.__dataclass_fields__.values()]
        ids = {name: f"{id}_share_{name}" for name in names}
        ids["document"] = f"{id}_artifact_share"
        return cls(**ids)


@dataclass
class ShareTarget:
    """What a share publishes, and the receipt it is remembered under."""

    kind: str
    key: str
    heading: str
    title: str | None
    # The document itself: another conversation can have one with its id.
    artifact: Any = None
    html: str | None = None
    code: str | None = None
    noun: str | None = None
    conversation: str | None = None


@dataclass(eq=False)
class _Share:
    """One opening of the dialog, and the copy it publishes."""

    target: ShareTarget
    receipt: dict[str, Any] | None
    access: str
    applied: str
    people: list[dict[str, Any]] = field(default_factory=list)
    touched: bool = False
    closed: bool = False
    abandoned: bool = False
    visitor: ConnectClient | None = None
    user: dict[str, Any] | None = None
    content: dict[str, Any] | None = None
    created: bool = False
    pending_access: str | None = None
    audience: asyncio.Task[list[dict[str, Any]] | None] | None = None
    # Access changes run one at a time, so one made quickly after another
    # sees the grants the first made.
    access_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # The tasks that can still call Connect as the viewer.
    tasks: set[asyncio.Task[Any]] = field(default_factory=set)


class ShareReceipts:
    """The copies a conversation has shared, saved with the conversation.

    Receipts belong to the conversation rather than its turns, so editing a
    message or switching branches keeps them and a new chat drops them.
    """

    def __init__(self, history: Any) -> None:
        self._history = history
        self._saved: dict[str, dict[str, Any]] = {}

        @history.on_restore
        def _(values: dict[str, Any]) -> None:
            self._saved = _copy(values.get("commons_shares") or {})

        @history.on_save
        def _(values: dict[str, Any]) -> None:
            values["commons_shares"] = _copy(self._saved)

        started = False

        @reactive.effect
        def _() -> None:
            nonlocal started
            id = history.conversation_id()
            if started and id is None:
                self._saved = {}
            started = True

    def conversation_id(self) -> str | None:
        with reactive.isolate():
            return self._history.conversation_id()

    def _ours(self, target: ShareTarget) -> bool:
        # A share that finishes after the viewer moved to another
        # conversation mustn't become that conversation's copy.
        return target.conversation == self.conversation_id()

    def get(self, key: str) -> dict[str, Any] | None:
        return self._saved.get(key)

    def remember(self, target: ShareTarget, content: Mapping[str, Any]) -> None:
        receipt = {
            "guid": content.get("guid"),
            "url": content.get("content_url"),
            "dashboard_url": content.get("dashboard_url"),
        }
        if self._ours(target):
            self._saved[target.key] = {**self._saved.get(target.key, {}), **receipt}

    def update(self, target: ShareTarget, fields: Mapping[str, Any]) -> None:
        if self._ours(target) and target.key in self._saved:
            self._saved[target.key].update(_copy(dict(fields)))

    def forget(self, target: ShareTarget) -> None:
        if self._ours(target):
            self._saved.pop(target.key, None)


def _copy(values: dict[str, Any]) -> dict[str, Any]:
    return json.loads(json.dumps(values))


def share_server(id: str, client: Any, chat: Any, session: Session) -> str | None:
    """Wire the share dialog for chat ``id``.

    Returns the input the drawer's share button sets, or None when this
    session can't share. The buttons show once the setup finds the session
    can share.
    """
    if not is_connect_runtime():
        return None
    root = session.root_scope()
    http_conn = getattr(root, "http_conn", None)
    token = http_conn.headers.get(_TOKEN_HEADER) if http_conn is not None else None
    if not token:
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    dialog = _ShareDialog(id, client, chat, session, token, loop)
    return session.ns(dialog.ids.document)


class _ShareDialog:
    def __init__(
        self,
        id: str,
        client: Any,
        chat: Any,
        session: Session,
        token: str,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self.id = id
        self.client = client
        self.chat = chat
        self.session = session
        self.token = token
        self.loop = loop
        self.ids = ShareIds.for_chat(id)
        self.receipts = ShareReceipts(chat.history)
        self.audience: str | None = None
        self.app: dict[str, Any] = {}
        # `current` is the share the open dialog shows; `busy` is the share
        # being published, until its deploy settles, which can outlast the
        # dialog.
        self.current: _Share | None = None
        self.busy: _Share | None = None
        # Whether receipts changed while an answer was streaming.
        self.unsaved = False
        self.tasks: set[asyncio.Task[Any]] = set()
        self.search_task: asyncio.Task[None] | None = None
        self.view: dict[str, reactive.Value[Any]] = {
            "url": reactive.value(None),
            "owner": reactive.value(None),
            "people": reactive.value([]),
            "loading": reactive.value(True),
            "results": reactive.value([]),
            "empty": reactive.value(None),
            "access": reactive.value("restricted"),
            "app_access": reactive.value(None),
            "status": reactive.value(None),
        }
        self._outputs()
        self._observers()
        session.on_ended(self.leave)
        self.spawn(self.setup())

    # -- plumbing --------------------------------------------------------

    def spawn(
        self, coro: Coroutine[Any, Any, Any], share: _Share | None = None
    ) -> asyncio.Task[Any]:
        """Run ``coro``, keeping ``share``'s client open until it is done."""
        task = self.loop.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        if share is not None:

            def done(task: asyncio.Task[Any]) -> None:
                share.tasks.discard(task)
                self.settle(share)

            share.tasks.add(task)
            task.add_done_callback(done)
        return task

    def settle(self, share: _Share) -> None:
        """Close a share's client once neither the dialog nor a task needs it."""
        if self.current is share or share.tasks or share.visitor is None:
            return
        share.visitor.close()

    def leave(self) -> None:
        """Take the open dialog's share out of it."""
        share, self.current = self.current, None
        if share is not None:
            self.settle(share)

    def explain(self, heading: str, message: str) -> None:
        """Show a message, which replaces any open dialog."""
        self.leave()
        share_modal(heading, message, self.session)

    @contextlib.asynccontextmanager
    async def locked(self) -> AsyncIterator[None]:
        """Change the dialog from a task, and send what changed."""
        async with reactive.lock():
            with session_context(self.session):
                yield
                await reactive.flush()

    def read(self, name: str) -> Any:
        with reactive.isolate():
            return self.view[name]()

    def show(self, share: _Share, **fields: Any) -> None:
        """Copy a share's state into the dialog, unless another replaced it."""
        if self.current is not share:
            return
        for name, value in fields.items():
            self.view[name].set(value)

    def fail(self, share: _Share, err: BaseException, what: str) -> None:
        if not isinstance(err, ShareError):
            logger.warning("%s on Posit Connect failed.", what, exc_info=err)
        message = share_error_message(err)
        if self.current is not share:
            ui.notification_show(message, type="error", session=self.session)
        elif share.content is None:
            # Without a link, nothing else in the dialog can work.
            self.explain(share.target.heading, message)
        else:
            self.show(share, status={"text": message, "error": True})

    def touch(self, share: _Share) -> None:
        """Keep a share the viewer acted on when the dialog closes."""
        share.touched = True
        if self.current is share:
            ui.update_action_button(self.ids.done, label="Done", session=self.session)

    def release(self, share: _Share) -> None:
        if self.busy is share:
            self.busy = None

    async def save_history(self) -> None:
        # Receipts are saved with the conversation, which otherwise saves
        # only when an answer finishes. While one streams, the save waits:
        # shinychat never replaces an exchange it has saved, so saving one
        # part-way through would lose the rest of its answer.
        self.unsaved = self.streaming()
        if self.unsaved:
            return
        try:
            await self.chat.history.save()
        except Exception:
            logger.debug("Couldn't save the conversation's shares.", exc_info=True)

    # -- setup -----------------------------------------------------------

    async def setup(self) -> None:
        # Attaching an integration restarts the app, so let this session
        # reconnect to the new process rather than show as disconnected.
        audience = await asyncio.to_thread(share_audience, self.allow_reconnect)
        if audience is None:
            return
        self.app = await asyncio.to_thread(app_info)
        # Viewer accounts can't publish, so they aren't offered the buttons.
        # If the role can't be read, the buttons show and a share reports
        # what went wrong.
        try:
            role = await asyncio.to_thread(visitor_role, self.token, audience)
        except Exception:  # noqa: BLE001 - a share reports it instead
            role = None
        async with self.locked():
            self.audience = audience
            if role != "viewer":
                share_insert_ui(self.session, self.ids)

    def allow_reconnect(self) -> None:
        """Let the page reconnect to the process Connect is about to start."""
        root = self.session.root_scope()
        # shiny has no public call for this message.
        message: dict[str, object] = {"allowReconnect": "force"}
        future = asyncio.run_coroutine_threadsafe(
            root._send_message(message), self.loop
        )
        try:
            future.result(timeout=10)
        except Exception:
            logger.debug("Couldn't allow the page to reconnect.", exc_info=True)

    # -- outputs ---------------------------------------------------------

    def _outputs(self) -> None:
        ids, ns, output = self.ids, self.session.ns, self.session.output

        @output(id=ids.people, suspend_when_hidden=False)
        @render.ui
        def _() -> TagChild:
            return share_people_ui(
                self.view["owner"](),
                self.view["people"](),
                ns(ids.remove),
                loading=self.view["loading"](),
            )

        @output(id=ids.results, suspend_when_hidden=False)
        @render.ui
        def _() -> TagChild:
            return share_results_ui(
                self.view["results"](), ns(ids.add), self.view["empty"]()
            )

        @output(id=ids.note, suspend_when_hidden=False)
        @render.ui
        def _() -> TagChild:
            return share_access_note(self.view["access"](), self.view["app_access"]())

        @output(id=ids.link, suspend_when_hidden=False)
        @render.ui
        def _() -> TagChild:
            return share_copy_button(self.view["url"](), ns(ids.copy))

        @output(id=ids.status, suspend_when_hidden=False)
        @render.ui
        def _() -> TagChild:
            return share_status_ui(self.view["status"](), ns(ids.update))

    # -- opening a share -------------------------------------------------

    def offer(self, target: ShareTarget) -> None:
        if target.title is None:
            target.title = share_title(
                share_fallback_title(self.app.get("title"), target.noun or target.kind)
            )
        if self.busy is not None:
            self.explain(target.heading, "A copy is still being published.")
            return
        target.conversation = self.receipts.conversation_id()
        receipt = self.receipts.get(target.key)
        receipt = _copy(receipt) if receipt is not None else None
        access = (receipt or {}).get("general") or "restricted"
        share = _Share(
            target=target,
            receipt=receipt,
            access=access,
            applied=access,
        )
        self.leave()
        self.current = share
        self.busy = share
        self.show(
            share,
            url=(receipt or {}).get("url"),
            owner=None,
            people=[],
            loading=True,
            results=[],
            empty=None,
            access=access,
            app_access=None,
            status=None,
        )
        ui.modal_show(
            share_dialog(
                target, access, self.ids, self.session.ns, first=receipt is None
            ),
            session=self.session,
        )
        self.spawn(self.publish(share), share)

    async def publish(self, share: _Share) -> None:
        """Open the share's copy, making one if there isn't one yet.

        A new copy is published right away; an existing one only when the
        viewer asks.
        """
        target = share.target
        assert self.audience is not None and target.title is not None
        try:
            guid = (share.receipt or {}).get("guid")
            opened = await asyncio.to_thread(
                share_open, self.token, self.audience, target.title, guid
            )
            async with self.locked():
                deploy = self.opened(share, opened)
            if deploy:
                await self.deploy(share)
        except Exception as err:  # noqa: BLE001 - the viewer hears why
            async with self.locked():
                if not share.abandoned:
                    self.show(share, loading=False)
                    self.fail(share, err, "Sharing")
        finally:
            self.release(share)

    def opened(self, share: _Share, opened: Any) -> bool:
        """Show the copy a share opened. True when it still needs a deploy."""
        target = share.target
        share.visitor = opened.visitor
        share.user = opened.user
        share.content = opened.content
        share.created = opened.created
        if opened.created:
            # Remembering new content before its deploy means a retry after
            # a failure updates it rather than making another. A replaced
            # copy's access choices don't carry over to the new one.
            self.receipts.forget(target)
            self.receipts.remember(target, opened.content)
            share.access = "restricted"
            share.applied = "restricted"
            # The receipt's copy may be gone, so the dialog shows the new one.
            if self.current is share:
                ui.update_select(
                    self.ids.access,
                    selected=share.pending_access or "restricted",
                    session=self.session,
                )
                if not share.touched:
                    ui.update_action_button(
                        self.ids.done, label="Cancel", session=self.session
                    )
        if share.closed and not share.touched and share.created:
            self.abandon(share)
            return False
        self.show(
            share,
            url=opened.content.get("content_url"),
            owner=user_principal(opened.user),
            loading=not opened.created,
            access=share.access,
        )
        share.audience = self.spawn(self.app_audience(share), share)
        if not opened.created:
            self.spawn(self.load_people(share), share)
        if share.pending_access is not None:
            self.set_access(share, share.pending_access)
        if opened.created:
            return True
        if (share.receipt or {}).get("fingerprint") != share_fingerprint(
            self.client, target
        ):
            self.show(
                share, status={"text": share_stale_text(target.kind), "update": True}
            )
        return False

    async def deploy(self, share: _Share) -> None:
        target = share.target
        visitor, content = share.visitor, share.content
        assert visitor is not None and content is not None
        async with self.locked():
            # The dialog can close between the copy opening and this deploy.
            if share.abandoned:
                return
            self.busy = share
            self.show(
                share, status={"text": "Publishing the latest version…", "busy": True}
            )
        try:
            store = getattr(self.client, "_artifacts", None)
            if target.kind == "conversation" and store is not None:
                # The copy includes every document, as rendered.
                await asyncio.wrap_future(store.rendered())
            fingerprint = share_fingerprint(self.client, target)
            archive = await asyncio.to_thread(
                share_archive, self.client, target, self.app
            )
            # The archive is read from the conversation on screen, so one the
            # viewer left meanwhile mustn't reach this copy's link.
            if self.moved(target):
                async with self.locked():
                    self.show(share, status={"text": _MOVED, "error": True})
                return
            await asyncio.to_thread(share_deploy, visitor, content["guid"], archive)
            async with self.locked():
                if share.abandoned:
                    return
                self.receipts.remember(target, content)
                self.receipts.update(target, {"fingerprint": fingerprint})
                await self.save_history()
                self.show(share, status=None)
        except Exception as err:  # noqa: BLE001 - the viewer hears why
            async with self.locked():
                if not share.abandoned:
                    self.fail(share, err, "Sharing")
        finally:
            self.release(share)

    def moved(self, target: ShareTarget) -> bool:
        """Whether the viewer left the conversation ``target`` shares."""
        return (
            target.kind == "conversation"
            and self.receipts.conversation_id() != target.conversation
        )

    def abandon(self, share: _Share) -> None:
        """Delete a first share closed before anyone could use its link."""
        share.abandoned = True
        self.release(share)
        self.receipts.forget(share.target)
        visitor, content = share.visitor, share.content
        if visitor is None or content is None:
            return

        async def delete() -> None:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(delete_content, visitor, content["guid"])

        self.spawn(delete(), share)

    async def app_audience(self, share: _Share) -> list[dict[str, Any]] | None:
        """Everyone who can open the app, or None when everyone can.

        It bounds whom the search offers, so a failure offers no one.
        """
        visitor = share.visitor
        assert visitor is not None
        try:
            access = await asyncio.to_thread(app_access, visitor)
            async with self.locked():
                self.show(share, app_access=access.get("access_type"))
                if self.current is share:
                    self.offer_access(share, access.get("access_type"))
            return await asyncio.to_thread(app_people, visitor, access)
        except Exception:
            logger.debug("Couldn't read who can open the app.", exc_info=True)
            return []

    def offer_access(self, share: _Share, app_access: str | None) -> None:
        """Offer "Anyone who can access this app" when the app is open.

        For an app open to everyone, or to everyone signed in, the copy can
        take the same access type. An app that lists its people isn't
        offered it, since granting them one by one would leave the copy's
        list to drift from the app's.
        """
        if app_access in _OPEN_ACCESS:
            ui.update_select(
                self.ids.access,
                choices=_access_choices(app_access),
                selected=share.pending_access or share.access,
                session=self.session,
            )

    async def load_people(self, share: _Share) -> None:
        visitor, content, user = share.visitor, share.content, share.user
        assert visitor is not None and content is not None and user is not None
        skip = {user["guid"]}

        def person(item: dict[str, Any]) -> dict[str, Any]:
            found = principal(visitor, item["principal_type"], item["principal_guid"])
            return {**found, "permission_id": item["id"]}

        try:
            items = await asyncio.to_thread(permissions, visitor, content["guid"])
            explicit = [p for p in items if p["principal_guid"] not in skip]
            people = await asyncio.gather(
                *(self.spawn(asyncio.to_thread(person, p), share) for p in explicit)
            )
            async with self.locked():
                share.people = list(people)
                self.show(share, people=share.people, loading=False)
        except Exception as err:  # noqa: BLE001 - the viewer hears why
            async with self.locked():
                self.show(share, loading=False)
                self.fail(share, err, "Reading who can see the copy")

    # -- access ----------------------------------------------------------

    def set_access(self, share: _Share, access: str) -> None:
        if share.content is None:
            share.pending_access = access if access != share.access else None
            return
        share.pending_access = None
        share.access = access
        self.spawn(self.apply_access_in_turn(share, access), share)

    async def apply_access_in_turn(self, share: _Share, access: str) -> None:
        async with share.access_lock:
            await self.apply_access(share, access)

    async def apply_access(self, share: _Share, access: str) -> None:
        visitor, content = share.visitor, share.content
        assert visitor is not None and content is not None
        guid = content["guid"]
        try:
            access_type = "acl"
            if access == "app":
                app = await asyncio.to_thread(app_access, visitor)
                async with self.locked():
                    self.show(share, app_access=app.get("access_type"))
                access_type = app.get("access_type")
                if access_type not in _OPEN_ACCESS:
                    raise RuntimeError(
                        f"The app's access type is {access_type!r}, which a "
                        "copy can't take."
                    )
            await asyncio.to_thread(set_access, visitor, guid, access_type)
            async with self.locked():
                share.applied = access
                self.receipts.update(share.target, {"general": access})
                await self.save_history()
        except Exception as err:  # noqa: BLE001 - the viewer hears why
            async with self.locked():
                # A change queued after this one still runs, so only the
                # latest is undone.
                if share.access == access:
                    share.access = share.applied
                    self.show(share, access=share.applied)
                    # The browser sends the selector's new value back as the
                    # viewer's choice for whichever share is open.
                    if self.current is share:
                        ui.update_select(
                            self.ids.access,
                            selected=share.applied,
                            session=self.session,
                        )
                self.fail(share, err, "Changing who can see the copy")

    # -- people ----------------------------------------------------------

    async def search(self, query: str) -> None:
        await asyncio.sleep(_SEARCH_DELAY)
        share = self.current
        query = query.strip()
        if share is None or share.visitor is None or share.audience is None:
            async with self.locked():
                self.view["results"].set([])
                self.view["empty"].set(None)
            return
        if len(query) < 2:
            async with self.locked():
                self.view["results"].set([])
                self.view["empty"].set(None)
            return
        visitor = share.visitor
        try:
            # A new keystroke cancels this search, which mustn't cancel the
            # audience every search reads.
            audience = await asyncio.shield(share.audience)
            if self.current is not share:
                return
            if audience is None:
                # Its thread runs on when a keystroke cancels this search.
                found = self.spawn(
                    asyncio.to_thread(search_principals, visitor, query), share
                )
                people = await asyncio.shield(found)
                scoped = False
            else:
                people = share_filter_people(audience, query)
                scoped = True
            async with self.locked():
                taken = {(share.user or {}).get("guid")}
                taken.update(p["guid"] for p in share.people)
                results = [p for p in people if p["guid"] not in taken]
                empty = None
                if not results:
                    empty = (
                        "No one with access to this app matches."
                        if scoped
                        else "No one matches."
                    )
                self.show(share, results=results, empty=empty)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - the viewer hears why
            async with self.locked():
                self.fail(share, err, "Searching people")

    def add(self, guid: str) -> None:
        share = self.current
        results = self.read("results")
        person = next((p for p in results if p["guid"] == guid), None)
        if share is None or share.content is None or person is None:
            return
        self.touch(share)
        ui.update_text(self.ids.search, value="", session=self.session)
        self.view["results"].set([])
        self.view["empty"].set(None)

        async def granted() -> None:
            visitor, content = share.visitor, share.content
            assert visitor is not None and content is not None
            try:
                permission = await asyncio.to_thread(
                    grant, visitor, content["guid"], guid, person["type"]
                )
                permission_id = permission["id"]
                async with self.locked():
                    share.people = [
                        *share.people,
                        {**person, "permission_id": permission_id},
                    ]
                    self.show(share, people=share.people)
            except Exception as err:  # noqa: BLE001 - the viewer hears why
                async with self.locked():
                    self.fail(share, err, "Adding a person")

        self.spawn(granted(), share)

    def remove(self, guid: str) -> None:
        share = self.current
        if share is None:
            return
        person = next((p for p in share.people if p["guid"] == guid), None)
        if person is None or share.visitor is None or share.content is None:
            return
        self.touch(share)
        visitor, content = share.visitor, share.content

        async def revoked() -> None:
            try:
                await asyncio.to_thread(
                    revoke, visitor, content["guid"], person["permission_id"]
                )
                async with self.locked():
                    share.people = [p for p in share.people if p["guid"] != guid]
                    self.show(share, people=share.people)
            except Exception as err:  # noqa: BLE001 - the viewer hears why
                async with self.locked():
                    self.fail(share, err, "Removing a person")

        self.spawn(revoked(), share)

    # -- inputs ----------------------------------------------------------

    def targets(self) -> dict[str, Callable[[Any], None]]:
        """What each input that opens the dialog does with its value."""
        return {
            self.ids.open: self.open_conversation,
            self.ids.document: self.open_document,
            self.ids.output: self.open_output,
        }

    def open_conversation(self, value: Any) -> None:
        heading = "Share this conversation"
        if self.streaming():
            self.explain(heading, "Wait for the answer to finish.")
        elif not self.client.get_turns():
            self.explain(heading, "There's nothing to share yet.")
        else:
            self.offer(share_conversation_target(shinychat_title(self.chat)))

    def open_document(self, value: Any) -> None:
        store = getattr(self.client, "_artifacts", None)
        artifact_id = value.get("artifact") if isinstance(value, dict) else None
        artifact = store.get(artifact_id) if store is not None else None
        if artifact is not None and artifact.status == "ready":
            self.offer(share_document_target(artifact))

    def open_output(self, value: Any) -> None:
        output_id = value.get("id") if isinstance(value, dict) else None
        target = share_output_target(self.client, output_id)
        # A tool's result joins the turns only once the answer finishes.
        if target is None and self.streaming():
            self.explain("Share", "Wait for the answer to finish.")
        elif target is None:
            self.explain(
                "Share",
                "This is no longer in the conversation, so it can't be shared.",
            )
        else:
            self.offer(target)

    def streaming(self) -> bool:
        with reactive.isolate():
            return self.chat.latest_message_stream.status() == "running"

    def _observers(self) -> None:
        ids = self.ids

        for name, handler in self.targets().items():
            self._on(name, self._when_ready(handler))

        @reactive.effect
        async def _() -> None:
            status = self.chat.latest_message_stream.status()
            if status != "running" and self.unsaved:
                await self.save_history()

        def update(value: Any) -> None:
            share = self.current
            if share is not None and share.content is not None and self.busy is None:
                self.spawn(self.deploy(share), share)

        def search(value: Any) -> None:
            if self.search_task is not None:
                self.search_task.cancel()
            self.search_task = self.spawn(self.search(str(value or "")))

        def add(value: Any) -> None:
            if isinstance(value, dict) and isinstance(value.get("guid"), str):
                self.add(value["guid"])

        def remove(value: Any) -> None:
            if isinstance(value, dict) and isinstance(value.get("guid"), str):
                self.remove(value["guid"])

        def access(value: Any) -> None:
            share = self.current
            if share is None or value == (share.pending_access or share.access):
                return
            self.touch(share)
            self.view["access"].set(value)
            self.set_access(share, value)

        def copy(value: Any) -> None:
            if self.current is not None:
                self.touch(self.current)

        def done(value: Any) -> None:
            share = self.current
            ui.modal_remove(session=self.session)
            if share is None:
                return
            share.closed = True
            # Deleting the copy needs the client, so it starts before leaving.
            if share.created and not share.touched and share.content is not None:
                self.abandon(share)
            self.leave()

        self._on(ids.update, update)
        self._on(ids.search, search, ignore_none=False)
        self._on(ids.add, add)
        self._on(ids.remove, remove)
        self._on(ids.access, access)
        self._on(ids.copy, copy)
        self._on(ids.done, done)

    def _when_ready(self, handler: Callable[[Any], None]) -> Callable[[Any], None]:
        def run(value: Any) -> None:
            if self.audience is not None:
                handler(value)

        return run

    def _on(
        self, name: str, handler: Callable[[Any], None], ignore_none: bool = True
    ) -> None:
        value = self.session.input[name]

        @reactive.effect
        @reactive.event(value, ignore_none=ignore_none)
        def _() -> None:
            handler(value())


def share_insert_ui(session: Session, ids: ShareIds) -> None:
    """Add the share script, the config it reads, and the toolbar's Share button.

    The script and config go in the body rather than the toolbar, so
    documents, plots, and tables can be shared even when the toolbar can't be
    found.
    """
    # A session that reconnects after the integration restart keeps its
    # page, so replace the UI the previous process inserted.
    ui.remove_ui(
        ".commons-share-config, .commons-share-toolbar",
        multiple=True,
        immediate=True,
        session=session,
    )
    ui.insert_ui(
        TagList(share_config_tag(session.ns(ids.output)), commons_share_dependency()),
        "body",
        where="beforeEnd",
        immediate=True,
        session=session,
    )
    toolbar = ui.toolbar(
        ui.toolbar_input_button(
            session.ns(ids.open),
            label="Share",
            icon=share_icon(),
            tooltip="Share conversation",
        )
    )
    toolbar.add_class("commons-share-toolbar")
    ui.insert_ui(
        toolbar,
        SHINYCHAT_TOOLBAR_SELECTOR,
        where="afterBegin",
        immediate=True,
        session=session,
    )


def share_conversation_target(title: str | None = None) -> ShareTarget:
    return ShareTarget(
        kind="conversation",
        key="conversation",
        heading="Share this conversation",
        title=share_title(title) if title is not None else None,
    )


def shinychat_title(chat: Any) -> str | None:
    """The title shinychat gave the conversation, from the model or a rename.

    Reads shinychat internals until it exposes the title
    (https://github.com/posit-dev/shinychat/issues/471). Any change to them
    falls back to the default title.
    """
    try:
        record = chat.history._controller.record
        # Without a `title_source`, the title is a placeholder: the first
        # message.
        if record is None or record.title_source is None:
            return None
        return record.title if isinstance(record.title, str) else None
    except Exception:  # noqa: BLE001 - the default title stands in
        return None


def share_document_target(artifact: Any) -> ShareTarget:
    return ShareTarget(
        kind="document",
        artifact=artifact,
        key=f"document:{artifact.id}",
        heading="Share this document",
        title=share_title(artifact.title),
    )


def share_output_target(client: Any, id: object) -> ShareTarget | None:
    """The plot or table ``id`` names, found in the conversation's turns."""
    if not isinstance(id, str):
        return None
    output = share_output_find(client.get_turns(), id)
    if output is None:
        return None
    noun = "table" if output.kind == "table" else "figure"
    # Without a title of its own, an output is named for the question it
    # answered.
    title = output.title or (
        truncate_title(output.question) if output.question else None
    )
    return ShareTarget(
        kind="output",
        key=f"output:{id}",
        heading=f"Share this {noun}",
        title=share_title(title) if title else None,
        html=output.html,
        code=output.code,
        noun=output.kind,
    )


def share_filter_people(
    people: Sequence[dict[str, Any]], query: str, limit: int = 8
) -> list[dict[str, Any]]:
    """People whose name or email contains ``query``, and groups whose name does."""
    query = query.lower()
    hits = [
        p
        for p in people
        if query in str(p.get("name") or "").lower()
        or (p.get("type") == "user" and query in str(p.get("detail") or "").lower())
    ]
    return hits[:limit]


def share_fingerprint(client: Any, target: ShareTarget) -> str:
    """What a copy shows, to tell whether it changed since it was published."""
    if target.kind == "conversation":
        store = getattr(client, "_artifacts", None)
        documents = sorted(store.ids()) if store is not None else []
        shown: Any = [
            shared_messages_json(client)[0],
            [_document_html(store, id) for id in documents],
        ]
    elif target.kind == "document":
        shown = [target.artifact.title, target.artifact.html]
    else:
        shown = [target.title, target.html, target.code]
    text = json.dumps(shown, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def share_stale_text(kind: str) -> str:
    if kind == "conversation":
        return "The conversation has changed since this copy was published."
    if kind == "document":
        return "The document has changed since this copy was published."
    return "This copy may be out of date."


def share_archive(client: Any, target: ShareTarget, app: Mapping[str, Any]) -> bytes:
    """The bundle Connect deploys for ``target``, as a gzipped tar."""
    with tempfile.TemporaryDirectory(prefix="commons-share-") as name:
        directory = Path(name)
        if target.kind == "conversation":
            write_conversation_bundle(client, directory, app, target.title or "")
        elif target.kind == "document":
            artifact = target.artifact
            write_document_bundle(directory, artifact.title, artifact.html, app)
        else:
            write_output_bundle(
                directory,
                kind=target.noun or "figure",
                title=target.title or "",
                markup=target.html or "",
                code=target.code,
                app=app,
            )
        return bundle_archive(directory)


def _document_html(store: Any, id: str) -> list[str] | None:
    artifact = store.get(id)
    return artifact.html if artifact is not None else None


def write_conversation_bundle(
    client: Any, directory: Path, app: Mapping[str, Any], title: str
) -> None:
    """A shared conversation: shinychat's page showing it, and its documents.

    Connect serves the copy as it is, so nothing in it can reach a model or
    take input.
    """
    store = getattr(client, "_artifacts", None)
    documents: dict[str, str] = {}
    # A trusted-only agent has no documents.
    for id in store.ids() if store is not None else []:
        artifact = store.get(id) if store is not None else None
        if artifact is None:
            continue
        path = f"documents/{id}.html"
        write_document_page(artifact.title, artifact.html, directory / path, app)
        documents[id] = path

    wire, deps = shared_messages_json(client)
    page = shinychat.page_chat(
        title,
        id="chat",
        theme=theme(),
        sidebar=False,
        drawer=False,
        footer=HTML(share_footer_html(app)),
    )
    # shiny-chat-container is private to shinychat. Without it, the copy
    # would publish with no messages, so the share fails instead.
    container = _find(page, _named("shiny-chat-container"))
    body = _find(page, _named("body"))
    if container is None or body is None:
        raise RuntimeError(
            "Can't find shinychat's `shiny-chat-container` to write the "
            "conversation into."
        )
    # Conversations saved before icons had a stable URL name the commons-chat
    # version of the deployment that streamed them, which they may outlive.
    dep = commons_chat_dependency()
    container.attrs["data-initial-messages"] = re.sub(
        r"commons-chat-[0-9.]+/", f"{dep.name}-{dep.version}/", wire
    )
    # A stored message's dependencies name their files without including
    # them, so keep the page's copy of any widget library a message needs.
    deps = [d for d in deps if d.name not in _SHINY_CLIENT]
    _drop_dependencies(page, _SHINY_CLIENT | (_SHINY_WIDGETS - {d.name for d in deps}))
    body.append(
        tags.style(".shiny-chat-composer { display: none; }"),
        tags.script(
            HTML(json.dumps(documents).replace("</", "<\\/")),
            type="application/json",
            id="commons-shared-documents",
        ),
        *deps,
    )
    # Dependencies sit under lib/, where shiny serves them, so URLs built for
    # the live app (like aside icons) resolve.
    HTMLDocument(page).save_html(str(directory / "index.html"), libdir="lib")
    write_static_manifest(directory)


def shared_messages_json(client: Any) -> tuple[str, list[Any]]:
    """The conversation as shinychat's element reads it, and its dependencies.

    Reads shinychat internals: it has no public way to serialize messages
    for its chat element (https://github.com/posit-dev/shinychat/issues/379),
    so this borrows the normalization its history restores with.
    """
    from chatlas._content import ToolInfo
    from shinychat._chat_types import initial_message_payload
    from shinychat._history_client import _group_chatlas_turns, normalize_turn_group
    from shinychat._htmltools_serialization import serialize_htmltools

    # A restored conversation's tool requests lost their definitions in
    # storage, and with them the titles and icons the live chat showed.
    tools = {tool.name: tool for tool in client.get_tools()}
    turns: list[Any] = []
    for turn in client.get_turns():
        dumped = turn.model_dump(mode="json", fallback=serialize_htmltools)
        contents = []
        for content, raw in zip(turn.contents, dumped["contents"], strict=True):
            # A restored reminder comes back as plain text, so its words
            # identify it too.
            if isinstance(content, ContentTurnReminder) or (
                isinstance(content, ContentText) and _is_reminder(content.text)
            ):
                continue
            if turn.role == "assistant" and type(content) is ContentText:
                raw["text"] = _projected_text(client, content.text)
                # The chat showed nothing for text that was only markup.
                if not raw["text"].strip():
                    continue
            if (
                isinstance(content, ContentToolRequest)
                and content.tool is None
                and content.name in tools
            ):
                info = ToolInfo.from_tool(tools[content.name])
                raw["tool"] = info.model_dump(mode="json")
            contents.append(raw)
        if contents:
            turns.append({**dumped, "contents": contents})

    entries: list[dict[str, Any]] = []
    deps: list[Any] = []
    for group in _group_chatlas_turns(turns):
        message = normalize_turn_group(group)
        if message is None:
            continue
        entry, message_deps = initial_message_payload(message)
        entries.append(entry)
        deps.extend(message_deps)
    return json.dumps(entries), deps


_REMINDERS = frozenset({BREVITY_TURN_REMINDER, RESTORED_CONVERSATION_REMINDER})


def _is_reminder(text: str) -> bool:
    """Whether restored text is a reminder the app added, such as a document's errors."""
    stripped = text.strip()
    return stripped in _REMINDERS or (
        stripped.startswith("<system-instruction>")
        and stripped.endswith("</system-instruction>")
    )


def _projected_text(client: Any, text: str) -> str:
    """The model's text as the chat showed it.

    Verified citations become asides, documents become links, and other
    reserved markup, such as an aside the model wrote itself, is dropped.
    """
    store = getattr(client, "_artifacts", None)

    def on_artifact(event: dict[str, Any]) -> str:
        if event.get("type") != "close" or store is None:
            return ""
        # The store refuses an invalid document, so the chat showed no link.
        try:
            parse_artifact_document(event["body"])
        except ArtifactInvalid:
            return ""
        return store.link_html(event["id"]) if store.get(event["id"]) else ""

    corpus = getattr(client, "_corpus", None) or []
    scanner = CitationScanner(corpus, on_artifact=on_artifact)
    return scanner.feed(text) + scanner.finish()


# -- markup -----------------------------------------------------------------


def _find(tag: Any, match: Callable[[Tag], bool]) -> Tag | None:
    if isinstance(tag, Tag):
        if match(tag):
            return tag
        children: Any = tag.children
    elif isinstance(tag, TagList):
        children = tag
    else:
        return None
    for child in children:
        found = _find(child, match)
        if found is not None:
            return found
    return None


# Shiny's client. With no server to connect to, shiny.js covers a static
# copy with its "disconnected" overlay.
_SHINY_CLIENT = frozenset({"shiny", "shiny-busy-indicators"})
# Shiny's input widgets, which a copy keeps only when a message uses one.
_SHINY_WIDGETS = frozenset(
    {"ionrangeslider", "strftime", "bootstrap-datepicker", "selectize"}
)


def _drop_dependencies(tag: Any, names: frozenset[str]) -> None:
    if isinstance(tag, Tag):
        children: Any = tag.children
    elif isinstance(tag, TagList):
        children = tag
    else:
        return
    children[:] = [
        child
        for child in children
        if not (isinstance(child, HTMLDependency) and child.name in names)
    ]
    for child in children:
        _drop_dependencies(child, names)


def _named(name: str) -> Callable[[Tag], bool]:
    return lambda tag: tag.name == name


def _classed(name: str) -> Callable[[Tag], bool]:
    return lambda tag: name in str(tag.attrs.get("class") or "").split()


def share_dialog(
    target: ShareTarget,
    access: str,
    ids: ShareIds,
    ns: Callable[[str], str],
    first: bool = True,
) -> Tag:
    """The share dialog.

    Until the viewer acts on a first share, closing the dialog discards the
    copy, so its button reads "Cancel".
    """
    search = ui.input_text(
        ns(ids.search), None, width="100%", placeholder="Add people and groups"
    )
    field_ = _find(search, _named("input"))
    if field_ is not None:
        field_.attrs.update(
            {"autocomplete": "off", "aria-label": "Add people and groups"}
        )
    access_label = f"{ns(ids.access)}-label"
    access_input = ui.input_select(
        ns(ids.access),
        None,
        # Until the app's access is known, only a copy shared with the app
        # before is offered that again.
        choices=_access_choices(None if access == "app" else "acl"),
        selected=access,
        width="fit-content",
    )
    select = _find(access_input, _named("select"))
    if select is not None:
        select.attrs["aria-labelledby"] = access_label
    # Live regions sit outside the rendered outputs, which would recreate
    # them with their text already in place, and screen readers don't
    # announce that.
    return share_modal_dialog(
        div(
            search,
            ui.output_ui(ns(ids.results), role="status"),
            tags.h6("People with access"),
            # Shiny replaces the placeholder once the people are known.
            div(
                share_people_ui(None, [], None, loading=True),
                id=ns(ids.people),
                class_="shiny-html-output",
            ),
            tags.h6("General access", id=access_label),
            div(
                access_input,
                ui.output_ui(ns(ids.note)),
                class_="commons-share-access",
            ),
            ui.output_ui(ns(ids.status), role="status"),
            class_="commons-share-dialog",
        ),
        title=f"Share “{truncate_title(target.title or '', 60)}”",
        footer=div(
            div(
                share_copy_button(None, None),
                id=ns(ids.link),
                class_="shiny-html-output",
                role="status",
            ),
            ui.input_action_button(
                ns(ids.done), "Cancel" if first else "Done", class_="btn-primary"
            ),
            class_="commons-share-actions",
        ),
        easy_close=False,
    )


def share_modal_dialog(*args: TagChild, **kwargs: Any) -> Tag:
    """A dialog with an accessible name.

    The class tells commons-share.js to return focus to whatever opened the
    dialog once it closes.
    """
    modal = ui.modal(*args, **kwargs)
    modal.add_class("commons-share-modal")
    modal.attrs["aria-labelledby"] = "commons-share-modal-title"
    title = _find(modal, _classed("modal-title"))
    if title is not None:
        title.attrs["id"] = "commons-share-modal-title"
    return modal


def share_modal(title: str, text: str, session: Session) -> None:
    ui.modal_show(
        share_modal_dialog(
            tags.p(text),
            title=title,
            footer=ui.modal_button("Close"),
            easy_close=True,
        ),
        session=session,
    )


def share_people_ui(
    owner: dict[str, Any] | None,
    people: Sequence[dict[str, Any]],
    remove_id: str | None,
    loading: bool = False,
) -> Tag:
    rows: list[TagChild] = [
        _person_row(
            person,
            span("Viewer", class_="commons-share-role"),
            tags.button(
                type="button",
                class_="btn-close commons-share-remove",
                aria_label=f"Remove {person['name']}",
                data_input=remove_id,
                data_guid=person["guid"],
            ),
        )
        for person in people
    ]
    if owner is not None:
        you = {**owner, "name": f"{owner['name']} (you)"}
        rows.insert(0, _person_row(you, span("Owner", class_="commons-share-role")))
    if loading:
        rows.append(_person_placeholder())
        if owner is None:
            rows.append(_person_placeholder())
    return div(
        *rows,
        class_="commons-share-people",
        aria_busy="true" if loading else None,
    )


def _person_placeholder() -> Tag:
    return div(
        span(class_="commons-share-avatar placeholder"),
        div(
            span(class_="placeholder col-6"),
            span(class_="placeholder placeholder-sm col-8"),
            class_="commons-share-placeholder-text",
        ),
        class_="commons-share-person-row placeholder-glow",
        aria_hidden="true",
    )


def share_results_ui(
    results: Sequence[dict[str, Any]], add_id: str, empty: str | None = None
) -> TagChild:
    if not results:
        if empty is None:
            return None
        return tags.p(empty, class_="commons-share-empty")
    return div(
        *(
            tags.button(
                _person_tag(person),
                type="button",
                class_="list-group-item list-group-item-action commons-share-pick",
                data_input=add_id,
                data_guid=person["guid"],
            )
            for person in results
        ),
        class_="list-group commons-share-results",
    )


def _person_row(person: dict[str, Any], *children: TagChild) -> Tag:
    return div(_person_tag(person), *children, class_="commons-share-person-row")


def _person_tag(person: dict[str, Any]) -> Tag:
    name = str(person.get("name") or "")
    return div(
        span(name[:1].upper(), class_="commons-share-avatar", aria_hidden="true"),
        div(
            div(name, class_="commons-share-name"),
            div(person.get("detail"), class_="commons-share-detail"),
        ),
        class_="commons-share-person",
    )


def share_access_note(access: str, app_access: str | None = None) -> Tag:
    """What "Anyone who can access this app" means for the app's access.

    It copies the app's access, which is anyone signed in to Connect or
    anyone on the internet.
    """
    if access != "app":
        text = "Only people with access can open it with the link."
    elif app_access == "all":
        text = "Anyone with the link can open it, without signing in."
    elif app_access == "logged_in":
        text = "Anyone signed in to Posit Connect can open it with the link."
    else:
        text = "Anyone who can open this app can open it with the link."
    return div(
        _bs_icon("people" if access == "app" else "lock"),
        span(text),
        class_="commons-share-note",
    )


def share_copy_button(url: str | None, copy_id: str | None) -> Tag:
    return tags.button(
        share_spinner() if url is None else _bs_icon("link-45deg"),
        "Preparing link…" if url is None else "Copy link",
        type="button",
        class_="btn btn-outline-primary commons-share-copy",
        disabled=url is None or None,
        data_url=url,
        data_input=copy_id,
    )


def share_status_ui(
    status: Mapping[str, Any] | None, update_id: str | None = None
) -> TagChild:
    if status is None:
        return None
    tone = "text-danger" if status.get("error") else "text-body-secondary"
    return tags.p(
        share_spinner() if status.get("busy") else None,
        span(status.get("text")),
        tags.button(
            "Update copy",
            type="button",
            class_="btn btn-sm btn-outline-primary commons-share-update",
            data_input=update_id,
        )
        if status.get("update")
        else None,
        class_=f"commons-share-status {tone}",
    )


def share_config_tag(output_input: str) -> Tag:
    """Where an output button's click goes, and the icon the script draws."""
    return span(
        share_icon(),
        class_="commons-share-config",
        hidden=True,
        data_output_input=output_input,
    )


def share_spinner() -> Tag:
    return span(class_="spinner-border spinner-border-sm", aria_hidden="true")
