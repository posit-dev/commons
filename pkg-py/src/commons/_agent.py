"""The agent: its layers, the tools they earn, and the rules a turn follows.

`pkg-r/R/agent.R` assembles the same agent for R, in the order this follows.
An `Agent` inherits directly from `chatlas.Chat`, in the same way R's agent
inherits from `ellmer::Chat`. It rejects `Chat` methods it does not
explicitly support, to prevent interaction without provenance and citation
tracking.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import copy
import logging
import warnings
import weakref
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from typing import Any, Literal, NoReturn, get_args

from chatlas import Chat, StreamController, Tool, Turn, UserTurn
from chatlas.types import (
    ChatResponse,
    Content,
    ContentToolRequest,
    SubmitInputArgsT,
)
from pydantic import BaseModel

from ._artifacts._commons import resolve_artifact_input
from ._artifacts._store import (
    ARTIFACT_FOLLOWUP_LIMIT,
    ArtifactStore,
    edit_artifact_tools,
    turns_artifact_values,
)
from ._citation_scan import CitationScanner
from ._citations import (
    CitationRequest,
    CorpusEntry,
    build_citation_corpus,
    turn_has_user_message,
)
from ._commons import Commons
from ._data_source import DataSource
from ._definitions import Registry
from ._execution._backend import Network
from ._execution._driver import Worker
from ._execution._thread import WorkerThread
from ._handles import HandleStore
from ._prompt import (
    EXECUTION_TOOL,
    render_system_prompt,
    system_prompt_data,
    system_prompt_template,
)
from ._provenance import collect_appended_tags, derive_provenance_tag, provenance_aside
from ._reminders import append_restored_conversation_reminder, append_turn_reminder
from ._run_python import run_python_description, run_python_tools
from ._semantic_models import semantic_registry
from ._tools import FirstTouch, ToolContext, build_commons_tools
from ._tracing import (
    as_current,
    check_trajectory_arguments,
    commons_span,
    enable_trajectory_tracing,
    record_provenance_span,
    start_turn_span,
    trajectory_user,
)

__all__ = ["Agent"]

EchoOptions = Literal["output", "all", "none", "text"]
Mode = Literal["normal", "trusted only"]

# How often a stream checks whether the stop button was pressed, in seconds.
STOP_POLL_INTERVAL = 0.1

logger = logging.getLogger(__name__)


class Agent(Chat[Any, Any]):
    """A trustworthy agent that answers questions about its data.

    Given a `chatlas.Chat` for the provider and model, and a `Commons` object
    with the data sources it can query, the trusted calculations of a
    semantic layer, and the prose of a context layer, an `Agent` answers
    questions with each answer classified by how it was produced.

    An `Agent` inherits directly from `chatlas.Chat` and relies on the
    chatlas infrastructure to set up the LLM provider and model. It
    initializes its own chat state and system prompt to ensure provenance
    and citation tracking. A system prompt set on `client` is ignored with a
    warning; use the `instructions` of `Commons` to add to the agent's system prompt
    instead. For best results, enable thinking where the provider and model
    support it. The `Commons` object stays available as `agent.commons`.

    `chat()` and `stream_async()` are the currently supported ways to
    interact with an `Agent`. The other entry points chatlas offers
    (`chat_async()`, `stream()`, `chat_structured()`, etc.)
    are disabled and raise `NotImplementedError`s because they are not (yet)
    tied in to the commons framework. The rest of chatlas's surface works as
    it does on any chat.

    The agent can run Python code that its model writes. The code runs in a
    separate, sandboxed Python process, which starts the first time the model
    runs code. `network` sets whether that process can reach the network:
    `"none"` (the default) or `"full"`. The sandbox works on Linux and macOS.
    For local development on another system, set the
    `COMMONS_ALLOW_UNSAFE_FALLBACK` environment variable to run the code with
    limited checks instead. Warning! These checks are not intended to be a
    security boundary.

    `mode` is `"normal"` (the default) or `"trusted only"`. A trusted-only
    agent has no `run_sql` or `run_python` tools: it answers only with trusted
    calculations, informs the user if there is no trusted calculation to answer
    the question, and shows no provenance markers. It does not start a Python
    process, so it needs no sandbox, and it cannot be combined with
    `network="full"`. It needs at least one measure, governed metric,
    or warehouse semantic model.

    A normal agent can also write documents: reports in Quarto's format,
    whose cells run when they render, each document in its own sandboxed
    session. In `stream_async()` a document knits as it streams, and when it
    runs with errors the model fixes them before the answer ends. `chat()`
    saves each document after the reply and prints where it was written.
    Each version is a directory with `report.qmd`, `_quarto.yml`, and the
    rendered `report.html`. The directories are temporary: they are deleted
    when the agent is garbage collected or Python exits, so copy any report
    you want to keep.

    `log` requests trajectory capture with OpenTelemetry (default `False`).
    It needs the `tracing` extra (`pip install 'commons[tracing]'`), and warns
    without it. On Posit Connect, the agent warns when the server cannot
    record trajectories, and turns on the content's Content Observability
    setting when the process is not yet traced. Connect must be >= 2026.09.0,
    with `OpenTelemetry.Enabled` and `OpenTelemetry.AllowContentInstrumentation`
    set to `true` by a server administrator. Elsewhere, the agent records only
    when a tracer provider is already installed. Logging also records the
    authenticated Shiny session user, when Connect supplies one, for
    attribution. `share_with` is a sequence of Connect usernames granted
    access to this content's trajectories once logging is live. Reading
    traces needs editor-level access, so the named users are added as
    collaborators on the content, which is a wider grant than trace access.
    They need an account that can publish. `share_with` applies only when
    `log=True`.

    Construction raises a TypeError if `client` is not a `chatlas.Chat`, if
    `commons` is not a `Commons`, if `log` is not a bool, or if `share_with`
    is not a sequence of strings; a ValueError if `mode` or `network` is not
    one of its values, if a trusted-only agent has `network="full"` or no
    trusted calculation; and a RuntimeError if this host cannot sandbox
    the session and the opt-in is not set.
    """

    def __init__(
        self,
        client: Chat,
        commons: Commons,
        *,
        mode: Mode = "normal",
        network: Network = "none",
        log: bool = False,
        share_with: Sequence[str] | None = None,
    ) -> None:
        if not isinstance(client, Chat):
            raise TypeError(
                "client must be a chatlas.Chat, e.g. from chatlas.ChatAnthropic(), "
                f"not {type(client).__name__}."
            )
        # What the client carried is warned about before any other argument
        # is checked, as pkg-r/R/agent.R does, so a bad later argument
        # does not eat the warning.
        _warn_ignored_client_state(client)
        if not isinstance(commons, Commons):
            raise TypeError(
                "commons must be a Commons object, e.g. from "
                f"commons.Commons(data_sources=...), not {type(commons).__name__}."
            )
        _check_choice("mode", mode, Mode)
        _check_choice("network", network, Network)
        trusted_only = mode == "trusted only"
        if trusted_only and network == "full":
            raise ValueError(
                'network="full" can\'t be combined with mode="trusted only", '
                "which has no Python session."
            )
        check_trajectory_arguments(log, share_with)
        sources = commons._sources
        semantic_layer = commons._semantic_layer
        context_layer = commons._context_layer
        definitions = commons._definitions
        instructions = commons._instructions
        semantic = semantic_registry(sources)
        with commons_span(
            "commons_agent_create",
            {
                "commons.agent.n_data_sources": len(sources),
                "commons.agent.has_context_layer": commons._has_context_layer,
                "commons.agent.n_measures": len(semantic_layer.measures),
                "commons.agent.n_definitions": len(definitions.records),
                "commons.agent.n_semantic_members": len(semantic.members),
                "commons.agent.n_calculations": len(semantic.calculations),
            },
        ):
            # Built here so a host that cannot sandbox the session fails now,
            # before any model asks to run code. The process starts on first use.
            # Without run_python there is nothing to sandbox.
            worker = (
                None
                if trusted_only
                else Worker(
                    network=network,
                    measure_sources=list(semantic_layer.source_text.values()),
                )
            )

            # Share the provider, which knows the chosen model; shallow-copy
            # the chat kwargs so later changes don't cross between the two.
            super().__init__(
                provider=client.provider, kwargs_chat=copy.copy(client.kwargs_chat)
            )
            # chatlas never generates one, so an id the caller chose is explicitly kept
            self.conversation_id = client.conversation_id
            _carry_model_params(self, client)

            self.commons = commons
            self._sources = sources
            self._context_layer = context_layer
            self._definitions = definitions
            self._measures = semantic_layer.measures
            self._injections = commons._injections
            self._first_touch = FirstTouch()
            self._trusted_only = trusted_only
            # Handles and citation requests serve the fallback path, which a
            # trusted-only agent does not have. Its empty corpus still strips
            # citation markup but rejects every citation, so none renders.
            self._handles = None if trusted_only else HandleStore()
            self._citation_request = None if trusted_only else CitationRequest()
            self._corpus = (
                []
                if trusted_only
                else build_citation_corpus(
                    self._context_layer, self._measures.values(), sources
                )
            )
            self._restore_reminder_pending = False
            # Documents run code too, so a trusted-only agent writes none.
            self._artifacts: ArtifactStore | None = None
            if not trusted_only:
                store = ArtifactStore(
                    lambda method, arguments: resolve_artifact_input(
                        commons, method, arguments
                    ),
                    network=network,
                )
                self._artifacts = store
                # The callback names only the store, so it never keeps the
                # agent alive.
                weakref.finalize(self, store.close)

            context = ToolContext(
                sources=sources,
                measures=self._measures,
                definitions=self._definitions,
                context_layer=self._context_layer,
                handles=self._handles,
                citation_request=self._citation_request,
                injections=self._injections,
                first_touch=self._first_touch,
                trusted_only=trusted_only,
                artifacts=self._artifacts,
            )
            tools = build_commons_tools(context)
            self._python: WorkerThread | None = None
            if worker is None:
                _check_trusted_tools(tools)
            else:
                self._add_run_python(tools, worker, context, network)
            self.set_tools(list(tools))
            self.system_prompt = _system_prompt(
                sources,
                self._definitions,
                instructions=instructions,
                tools=tools,
                model=self.model,
                trusted_only=trusted_only,
            )

        # After construction succeeds, so a failure has changed nothing on
        # Connect, and outside the setup span, which times only the build.
        self._tracing = enable_trajectory_tracing(
            log=log, share_with=share_with, stacklevel=_CALLER
        )

    def _add_run_python(
        self,
        tools: list[Tool],
        worker: Worker,
        context: ToolContext,
        network: Network,
    ) -> None:
        python = WorkerThread(worker)
        self._python = python
        # Close the session's process and thread when the agent is collected
        # or the interpreter exits. The callback names only the WorkerThread,
        # so the finalizer never keeps the agent alive.
        weakref.finalize(self, python.close)
        self._run_python, self._run_python_sync = run_python_tools(
            python,
            context,
            run_python_description(
                [tool.name for tool in tools],
                has_measures=bool(self._measures),
                network=network,
            ),
            network,
        )
        tools.append(self._run_python)

    def __repr__(self) -> str:
        count = len(self._sources)
        plural = "" if count == 1 else "s"
        return f"A commons agent over {count} data source{plural}."

    def __deepcopy__(self, memo: dict[int, Any]) -> NoReturn:
        # chatlas Chat objects can be deep-copied to fork a conversation,
        # Because an Agent may have database connections (which can't be copied)
        # we explicitly forbid deep copying with a clear error.
        raise NotImplementedError(
            "A commons agent cannot be copied: it holds database connections "
            "that copying cannot reach. Build a second agent instead."
        )

    # ---- asking it something ---------------------------------------------

    def chat(
        self,
        *args: Content | str,
        echo: EchoOptions = "output",
        stream: bool = True,
        kwargs: SubmitInputArgsT | None = None,
    ) -> ChatResponse:
        """Ask a question and wait for the whole answer.

        A reminder queued with `queue_restore_reminder()` rides this turn,
        and a turn that fails leaves it queued for the next one.

        Documents the reply writes are saved after it, in a temporary
        directory that is deleted with the agent. One that runs with errors
        gets up to two hidden turns in which the model fixes it.
        """
        was_pending = self._restore_reminder_pending
        inputs = self._prepare_turn_inputs(args)
        self._reset_citation_request()
        swaps = self._sync_tools()
        for sync_tool, _ in swaps:
            self.register_tool(sync_tool, force=True)
        turn = start_turn_span(trajectory_user()) if self._tracing else None
        try:
            with as_current(turn):
                n_turns = len(self.get_turns())
                response = super().chat(
                    *inputs, echo=echo, stream=stream, kwargs=kwargs
                )
                self._consume_restore_reminder(was_pending)
                store = self._artifacts
                for followups in range(ARTIFACT_FOLLOWUP_LIMIT + 1):
                    if store is None:
                        break
                    turns = self.get_turns()
                    store.save_turn_documents(turns[n_turns:], echo=echo != "none")
                    if followups == ARTIFACT_FOLLOWUP_LIMIT or not store.reminders:
                        break
                    # As in a stream, the model fixes what failed to render in
                    # a hidden turn, and its reply to that turn is the answer.
                    n_turns = len(turns)
                    response = super().chat(
                        *self._prepare_turn_inputs([]),
                        echo=echo,
                        stream=stream,
                        kwargs=kwargs,
                    )
        finally:
            if turn is not None:
                turn.end()
            for _, async_tool in swaps:
                self.register_tool(async_tool, force=True)
        return response

    def _sync_tools(self) -> list[tuple[Tool, Tool]]:
        """The registered async tools with their sync variants, for ``chat()``.

        A synchronous chat cannot await an async tool, so chatlas refuses to
        run while one is registered.
        """
        swaps: list[tuple[Tool, Tool]] = []
        names = {tool.name: tool for tool in self.get_tools()}
        if EXECUTION_TOOL in names:
            swaps.append((self._run_python_sync, self._run_python))
        edit = names.get("edit_artifact")
        if isinstance(edit, Tool) and self._artifacts is not None:
            swaps.append((edit_artifact_tools(self._artifacts)[1], edit))
        return swaps

    async def stream_async(
        self,
        *args: Content | str,
        content: Literal["text", "all"] = "text",
        echo: EchoOptions = "none",
        data_model: type[BaseModel] | None = None,
        kwargs: SubmitInputArgsT | None = None,
        controller: StreamController | None = None,
    ) -> AsyncGenerator[Any, None]:
        """Ask a question and stream the answer as it arrives.

        The signature is identical to chatlas's, so a chat UI can drive this agent
        directly and needs the attachment content, the mode, and the controller its
        stop button cancels through.

        An Agent does not accept `data_model`. If you pass it, this
        method raises NotImplementedError. In chatlas, using `data_model` means
        the chunks are JSON that the caller parses as one document. The agent adds
        provenance markers and citations to the stream that are not compatible with
        `data_model`, so it is explicitly forbidden.
        """
        if data_model is not None:
            raise NotImplementedError(
                "stream_async(data_model=...) is not available on a commons "
                "agent: the provenance marker and citations it appends would leave the "
                "streamed JSON unparseable."
            )
        from_index = len(self.get_turns())
        was_pending = self._restore_reminder_pending
        inputs = self._prepare_turn_inputs(args)
        self._reset_citation_request()
        raw = await super().stream_async(
            *inputs,
            content=content,
            echo=echo,
            kwargs=kwargs,
            controller=controller,
        )
        # Read now: the stream is pulled outside the session that asked.
        user = trajectory_user() if self._tracing else None

        async def followup() -> AsyncGenerator[Any, None]:
            # A hidden turn whose only inputs are the pending instructions.
            return await super(Agent, self).stream_async(
                *self._prepare_turn_inputs([]),
                content=content,
                echo=echo,
                kwargs=kwargs,
                controller=controller,
            )

        return self._projected(raw, from_index, was_pending, controller, user, followup)

    # Citations are always projected, so reserved model markup cannot reach
    # the browser whatever the display layer does with the stream.
    async def _projected(
        self,
        raw: AsyncGenerator[Any, None],
        from_index: int,
        was_pending: bool,
        controller: StreamController | None = None,
        user: str | None = None,
        followup: Callable[[], Awaitable[AsyncGenerator[Any, None]]] | None = None,
    ) -> AsyncGenerator[str | Content, None]:
        # `raw` is the stream chatlas returns, before citation projection.
        turn = start_turn_span(user) if self._tracing else None
        store = self._artifacts
        scanner = CitationScanner(
            self._corpus,
            on_artifact=store.scan_handler() if store is not None else None,
        )
        # Whether text has arrived since the last break between tool rounds.
        text_open = False
        try:
            # chatlas checks the controller only between chunks, so a running
            # tool call would otherwise finish before a stop takes effect.
            watch = (
                asyncio.ensure_future(self._stop_tools_when(controller))
                if controller is not None and self._python is not None
                else None
            )
            followups = 0
            while True:
                try:
                    while True:
                        # chatlas starts its spans on the first pull of `raw`,
                        # under whatever is current then. The turn span is
                        # current only while `raw` is pulled: this generator's
                        # body runs in whichever context pulls it, so a span
                        # attached across a `yield` could be detached in
                        # another.
                        with as_current(turn):
                            try:
                                chunk = await anext(raw)
                            except StopAsyncIteration:
                                break
                        # A provider's structured content passes through
                        # untouched; only the model's own text can carry the
                        # reserved dialect.
                        if not isinstance(chunk, str):
                            # With content="all", chatlas puts no text between
                            # tool rounds. A tag counts only at the start of a
                            # line, so end the line the call interrupts.
                            if text_open and isinstance(chunk, ContentToolRequest):
                                text_open = False
                                gap = scanner.feed("\n\n")
                                if gap:
                                    yield gap
                            yield chunk
                            continue
                        text_open = True
                        projected = scanner.feed(chunk)
                        if projected:
                            yield projected
                finally:
                    if watch is not None:
                        watch.cancel()
                    # A consumer that walks away early without cancelling
                    # still closes the provider's stream.
                    await raw.aclose()

                self._consume_restore_reminder(was_pending)

                tail = scanner.finish()
                if tail:
                    yield tail

                # Documents written in this reply may still be rendering. Once
                # they finish, any errors go back to the model in a hidden
                # turn, so the same response carries the fix.
                if (
                    store is None
                    or followup is None
                    or followups >= ARTIFACT_FOLLOWUP_LIMIT
                    or _cancelled(controller)
                ):
                    break
                await _until_settled(store.settled(), controller)
                if not store.reminders or _cancelled(controller):
                    break
                followups += 1
                raw = await followup()
                watch = (
                    asyncio.ensure_future(self._stop_tools_when(controller))
                    if controller is not None and self._python is not None
                    else None
                )
                gap = scanner.feed("\n\n")
                if gap:
                    yield gap

            tag = derive_provenance_tag(
                collect_appended_tags(self.get_turns(), from_index),
                scanner.any_verified,
            )
            if turn is not None:
                try:
                    record_provenance_span(turn, tag, scanner.candidates)
                except Exception:
                    # Telemetry must not cost the user the answer.
                    logger.debug("Recording the provenance span failed", exc_info=True)

            # A trusted-only agent shows no provenance marker.
            aside = "" if self._trusted_only else provenance_aside(tag)
            if aside:
                yield aside
        finally:
            # A stream that failed or was closed inside a document drops it,
            # which stops its run.
            scanner.finish()
            if turn is not None:
                turn.end()

    async def _stop_tools_when(self, controller: StreamController) -> None:
        """Stop running Python calls and edits once ``controller`` is cancelled."""
        while True:
            await asyncio.sleep(STOP_POLL_INTERVAL)
            # chatlas still makes the reply's remaining tool calls after a
            # stop, so keep stopping them until the stream ends.
            if not controller.cancelled:
                continue
            if self._python is not None:
                self._python.stop_calls()
            if self._artifacts is not None:
                # On another thread, because a stopped edit still writes its files.
                await asyncio.to_thread(self._artifacts.stop_edits)

    # ---- chatlas.Chat entry points an Agent does not support ----------------------

    def chat_async(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise NotImplementedError(_unrouted("chat_async"))

    def stream(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise NotImplementedError(_unrouted("stream"))

    def chat_structured(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise NotImplementedError(_unrouted("chat_structured"))

    def chat_structured_async(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise NotImplementedError(_unrouted("chat_structured_async"))

    def extract_data(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise NotImplementedError(_unrouted("extract_data"))

    def extract_data_async(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise NotImplementedError(_unrouted("extract_data_async"))

    def to_solver(self, *args: Any, **kwargs: Any) -> NoReturn:
        # chatlas's solver answers each eval sample through `chat_async()` or
        # `chat_structured_async()`, so it would raise mid-eval anyway.
        raise NotImplementedError(
            "A commons agent has no to_solver(): the solver it returns "
            "answers through chat_async(), which an agent does not provide."
        )

    # ---- what the agent knows --------------------------------------------

    def citation_corpus(self) -> list[CorpusEntry]:
        """The trusted text this agent's citations are verified against."""
        return list(self._corpus)

    def prewarm(self) -> None:
        """Build the caches the first question would otherwise pay for.

        Failures propagate: a direct call is typically warming caches ahead
        of a deployment, so a cold cache should fail the deploy.
        """
        layer = self._context_layer
        if layer is not None and layer.docs:
            with commons_span(
                "commons_context_prewarm",
                {
                    "commons.context.n_docs": len(layer.docs),
                    "commons.context.cache_hit": layer._is_built(),
                },
            ):
                layer.prewarm()
        for source in self._sources.values():
            source.ensure_loaded()

    # ---- the turn rules ---------------------------------------------------

    def add_turn(self, turn: Turn) -> None:
        """Add a turn, restarting the citation request if a person spoke.

        A user turn of nothing but tool results is the same question still
        running, and an assistant turn is nobody asking anything.
        """
        if isinstance(turn, UserTurn) and turn_has_user_message(turn):
            self._reset_citation_request()
        super().add_turn(turn)

    def set_turns(self, turns: Sequence[Turn]) -> None:
        """Replace the conversation, dropping any reminder queued for it."""
        self._restore_reminder_pending = False
        # Editing a message or switching branches keeps only some of the
        # turns, so the documents become what those turns wrote, as of their
        # last version there. They render again when they're next needed.
        if self._artifacts is not None:
            self._artifacts.reset()
            self._artifacts.restore(turns_artifact_values(turns))
        super().set_turns(turns)

    def _reset_citation_request(self) -> None:
        if self._citation_request is not None:
            self._citation_request.reset()

    def queue_restore_reminder(self) -> None:
        """Tell the next turn that the session behind its history is gone."""
        self._restore_reminder_pending = True

    def _prepare_turn_inputs(
        self, inputs: Sequence[Content | str]
    ) -> list[Content | str]:
        prepared = append_turn_reminder(inputs, self.model)
        if self._artifacts is not None:
            prepared = [*prepared, *self._artifacts.take_reminders()]
        # The reminder is about the Python session, which a trusted-only
        # agent does not have.
        if self._restore_reminder_pending and not self._trusted_only:
            prepared = append_restored_conversation_reminder(prepared)
        return prepared

    # Only a reminder that was pending when the turn started is spent, so a
    # turn that failed, or one whose stream was never consumed, leaves the
    # next turn to deliver it.
    def _consume_restore_reminder(self, was_pending: bool) -> None:
        if was_pending:
            self._restore_reminder_pending = False


def _check_choice(name: str, value: object, choices: Any) -> None:
    allowed = get_args(choices)
    if value not in allowed:
        listed = " or ".join(f'"{choice}"' for choice in allowed)
        raise ValueError(f"{name} must be one of {listed}, not {value!r}.")


_TRUSTED_TOOLS = ("call_measure", "call_metrics", "call_calculation")


def _check_trusted_tools(tools: Sequence[Tool]) -> None:
    if any(tool.name in _TRUSTED_TOOLS for tool in tools):
        return
    raise ValueError(
        'mode="trusted only" needs at least one trusted calculation. Add '
        "measures to semantic_layer, trusted metric definitions to a data "
        "dictionary, or a warehouse semantic model."
    )


# The stacklevel that reaches whoever built the agent, from a function called
# straight from __init__: the warnings below, and trajectory logging setup.
_CALLER = 3


def _warn_ignored_client_state(client: Chat) -> None:
    """Warn about whatever the agent's own chat will not carry over."""
    if client.system_prompt is not None:
        warnings.warn(
            "The system prompt set on client is ignored; commons builds its "
            "own. Use `instructions` to add to commons' prompt.",
            stacklevel=_CALLER,
        )
    if client.get_turns():
        warnings.warn(
            "An agent starts a new conversation, so the turns on client are "
            "not carried over. Restore them with the agent's set_turns().",
            stacklevel=_CALLER,
        )


def _unrouted(name: str) -> str:
    """Why an inherited entry point is closed, and what to ask instead."""
    return (
        f"A commons agent has no {name}(): it would submit a turn outside "
        "commons' turn handling, and the answer would carry neither the "
        "citation scanner's work nor a provenance marker. Ask the agent "
        "with chat() or stream_async()."
    )


def _carry_model_params(agent: Chat, client: Chat) -> None:
    """Move whatever `set_model_params()` put on the caller's chat.

    The agent brings its own system prompt and tools and starts an empty
    conversation, as `pkg-r/R/commons.R` does when it initializes from the
    client's provider, so the model parameters are all there is to carry.
    """
    # chatlas has the setter for these and no getter, so they are read off the
    # attribute behind it and written back through the public setter, which
    # checks them against the provider again. An attribute that is missing, or
    # no longer a mapping, has to be told apart from an empty one, which means
    # nothing was set: dropping a temperature in silence is worse than saying
    # that this chatlas does not show what was set.
    params = getattr(client, "_standard_model_params", None)
    if not isinstance(params, Mapping):
        warnings.warn(
            "Any model parameters set on client with set_model_params() are "
            "not carried onto the agent: this version of chatlas does not "
            "expose them.",
            stacklevel=_CALLER,
        )
    elif params:
        agent.set_model_params(**dict(params))


def _system_prompt(
    sources: Mapping[str, DataSource],
    definitions: Registry,
    instructions: str | None,
    tools: Sequence[Tool],
    model: str | None,
    trusted_only: bool = False,
) -> str:
    data = system_prompt_data(
        sources,
        definitions,
        instructions=instructions,
        tools=[tool.name for tool in tools],
        model=model,
        trusted_only=trusted_only,
    )
    return render_system_prompt(system_prompt_template(), data)


def _cancelled(controller: StreamController | None) -> bool:
    return controller is not None and bool(controller.cancelled)


async def _until_settled(
    settled: concurrent.futures.Future[None], controller: StreamController | None
) -> None:
    """Wait for ``settled``, or until the stream is stopped, whichever is first."""
    waiting = asyncio.wrap_future(settled)
    while not waiting.done():
        if _cancelled(controller):
            return
        await asyncio.wait({waiting}, timeout=STOP_POLL_INTERVAL)
