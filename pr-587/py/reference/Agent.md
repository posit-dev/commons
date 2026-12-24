## Agent


A trustworthy agent that answers questions about its data.


Usage

``` python
Agent(
    client,
    commons,
    *,
    mode="normal",
    network="none",
    log=False,
    share_with=None
)
```


Given a `chatlas.Chat` for the provider and model, and a [Commons](Commons.md#commons.Commons) object with the data sources it can query, the trusted calculations of a semantic layer, and the prose of a context layer, an [Agent](Agent.md#commons.Agent) answers questions with each answer classified by how it was produced.

An [Agent](Agent.md#commons.Agent) inherits directly from `chatlas.Chat` and relies on the chatlas infrastructure to set up the LLM provider and model. It initializes its own chat state and system prompt to ensure provenance and citation tracking. A system prompt set on `client` is ignored with a warning; use the `instructions` of [Commons](Commons.md#commons.Commons) to add to the agent's system prompt instead. For best results, enable thinking where the provider and model support it. The [Commons](Commons.md#commons.Commons) object stays available as `agent.commons`.

[chat()](Agent.chat.md#commons.Agent.chat) and [stream_async()](Agent.stream_async.md#commons.Agent.stream_async) are the currently supported ways to interact with an [Agent](Agent.md#commons.Agent). The other entry points chatlas offers ([chat_async()](Agent.chat_async.md#commons.Agent.chat_async), [stream()](Agent.stream.md#commons.Agent.stream), [chat_structured()](Agent.chat_structured.md#commons.Agent.chat_structured), etc.) are disabled and raise `NotImplementedError`s because they are not (yet) tied in to the commons framework. The rest of chatlas's surface works as it does on any chat.

The agent can run Python code that its model writes. The code runs in a separate, sandboxed Python process, which starts the first time the model runs code. `network` sets whether that process can reach the network: `"none"` (the default) or `"full"`. The sandbox works on Linux and macOS. For local development on another system, set the `COMMONS_ALLOW_UNSAFE_FALLBACK` environment variable to run the code with limited checks instead. Warning! These checks are not intended to be a security boundary.

`mode` is `"normal"` (the default) or `"trusted only"`. A trusted-only agent has no [run_sql](Commons.run_sql.md#commons.Commons.run_sql) or `run_python` tools: it answers only with trusted calculations, informs the user if there is no trusted calculation to answer the question, and shows no provenance markers. It does not start a Python process, so it needs no sandbox, and it cannot be combined with `network="full"`. It needs at least one measure, governed metric, or warehouse semantic model.

A normal agent can also write documents: reports in Quarto's format, whose cells run when they render, each document in its own sandboxed session. In [stream_async()](Agent.stream_async.md#commons.Agent.stream_async) a document knits as it streams, and when it runs with errors the model fixes them before the answer ends. [chat()](Agent.chat.md#commons.Agent.chat) saves each document after the reply and prints where it was written. Each version is a directory with `report.qmd`, `_quarto.yml`, and the rendered `report.html`. The directories are temporary: they are deleted when the agent is garbage collected or Python exits, so copy any report you want to keep.

`log` requests trajectory capture with OpenTelemetry (default `False`). It needs the `tracing` extra (`pip install 'commons[tracing]'`), and warns without it. On Posit Connect, the agent warns when the server cannot record trajectories, and turns on the content's Content Observability setting when the process is not yet traced. Connect must be \>= 2026.09.0, with `OpenTelemetry.Enabled` and `OpenTelemetry.AllowContentInstrumentation` set to `true` by a server administrator. Elsewhere, the agent records only when a tracer provider is already installed. Logging also records the authenticated Shiny session user, when Connect supplies one, for attribution. `share_with` is a sequence of Connect usernames granted access to this content's trajectories once logging is live. Reading traces needs editor-level access, so the named users are added as collaborators on the content, which is a wider grant than trace access. They need an account that can publish. `share_with` applies only when `log=True`.

Construction raises a TypeError if `client` is not a `chatlas.Chat`, if `commons` is not a [Commons](Commons.md#commons.Commons), if `log` is not a bool, or if `share_with` is not a sequence of strings; a ValueError if `mode` or `network` is not one of its values, if a trusted-only agent has `network="full"` or no trusted calculation; and a RuntimeError if this host cannot sandbox the session and the opt-in is not set.
