# Changelog

All notable changes to the Python package, by release.

## 0.1.0 (2026-11-25)

First release. commons builds chat agents that answer questions about your data and show how far to trust each answer.

### Agent and trust

- `Commons(client, data_sources=...)` builds an agent on a [chatlas](https://posit-dev.github.io/chatlas/) chat, so it works with the model providers that chatlas supports. Ask it questions with `chat()` or `stream_async()` ([posit-dev/commons#322](https://github.com/posit-dev/commons/pull/322)).
- With `stream_async()`, which the chat app uses, commons gives an answer a provenance outcome from the tools that the agent called to make it. An answer that uses only trusted calculations is `Trusted` and shows a green marker. An answer that uses SQL or Python that the agent wrote is `Cited` if commons verifies a quote from a trusted source, and shows that quote as a citation. Otherwise, it is `Untrusted` and shows a yellow marker. An answer that used no data tool has no outcome ([posit-dev/commons#308](https://github.com/posit-dev/commons/pull/308)).
- The agent can write and run Python code, for example to reshape a query result, or to draw a chart if matplotlib is installed. The code runs in a separate, sandboxed process, with no network access unless you set `network="full"`. The sandbox needs Linux or macOS. If a host cannot provide it, commons refuses to build the agent unless you allow a fallback for local development, which is not a security boundary ([posit-dev/commons#417](https://github.com/posit-dev/commons/pull/417)).

### Data sources

- `data_source()` accepts pandas and polars data frames, a pins board, or a SQLAlchemy engine. commons refuses SQL from the agent that is not a read-only query. This check is not a security boundary, so connect with a read-only database role ([posit-dev/commons#239](https://github.com/posit-dev/commons/pull/239), [posit-dev/commons#245](https://github.com/posit-dev/commons/pull/245)).
- For a Snowflake or Databricks engine, `data_source()` reads the warehouse's catalog. If the catalog is too large for the system prompt, the agent searches it ([posit-dev/commons#282](https://github.com/posit-dev/commons/pull/282)).
- A `data-dict.yaml` file can describe the tables of a data source ([posit-dev/commons#253](https://github.com/posit-dev/commons/pull/253)).

### Trusted calculations and context

- `@measure` and `semantic_layer()` let the agent call your own Python functions. A measure can return a value, a table, a plot, or a styled table ([posit-dev/commons#256](https://github.com/posit-dev/commons/pull/256), [posit-dev/commons#422](https://github.com/posit-dev/commons/pull/422)).
- The `definitions` in a data dictionary are trusted metrics, filters, and derived values. commons compiles them to SQL for DuckDB, Snowflake, or Databricks ([posit-dev/commons#272](https://github.com/posit-dev/commons/pull/272), [posit-dev/commons#273](https://github.com/posit-dev/commons/pull/273)).
- The agent can use the metrics in Snowflake semantic views and Databricks metric views, and run the verified queries that a Snowflake semantic view declares ([posit-dev/commons#492](https://github.com/posit-dev/commons/pull/492), [posit-dev/commons#494](https://github.com/posit-dev/commons/pull/494), [posit-dev/commons#495](https://github.com/posit-dev/commons/pull/495)).
- `context_layer()` lets the agent search your Markdown documents and quote them in its answers ([posit-dev/commons#240](https://github.com/posit-dev/commons/pull/240), [posit-dev/commons#241](https://github.com/posit-dev/commons/pull/241)).

### Chat app

- `commons.ui.app()` runs an agent as a complete Shiny app for local development. For a deployed app, use `commons.ui.theme()` and `commons.ui.server()`. Both need the `shiny` extra ([posit-dev/commons#339](https://github.com/posit-dev/commons/pull/339), [posit-dev/commons#342](https://github.com/posit-dev/commons/pull/342)).

### Logging and improvement

- `Commons(log=True)` records conversations with OpenTelemetry. It needs the `tracing` extra. [Logging conversations](https://posit-dev.github.io/commons/py/user-guide/get-started.html#logging-conversations) describes the setup that your app or your Posit Connect server needs. On Connect, `share_with` lets the people you name read the conversations by adding them as collaborators, so they can also edit the content ([posit-dev/commons#523](https://github.com/posit-dev/commons/pull/523)).
- `trajectory_read()` reads logged conversations back, from local trace files or from Posit Connect ([posit-dev/commons#538](https://github.com/posit-dev/commons/pull/538), [posit-dev/commons#540](https://github.com/posit-dev/commons/pull/540)).
- The package includes a skill that helps a coding agent build and improve a commons project ([posit-dev/commons#553](https://github.com/posit-dev/commons/pull/553)).
