# Changelog

All notable changes to the Python package. Each release has a section. Changes that are not released yet go under "Unreleased".

## Unreleased

### Breaking changes

- `commons.Commons()` now builds a commons object, and the new `commons.Agent()` builds the chat agent over it: `Agent(client, commons=Commons(data_sources=...))`. The old call, `Commons(client, ...)`, still returns an agent but shows a `FutureWarning`. That agent is not a `Commons`, so an `isinstance` check fails, and mypy reports the old call as an error. Move `network`, `log`, and `share_with` to `Agent()` ([posit-dev/commons#459](https://github.com/posit-dev/commons/issues/459)).
- On Posit Connect, `trajectory_read()` now raises an error when the server is older than Connect 2026.09.0.

### New features

- A `Commons` object can be used from code, without a model. `search()` finds measures, governed metrics, and trusted queries. `measure()` runs a measure and returns its value. `metrics()` and `calculation()` run governed metrics and trusted queries, and `run_sql()` runs your own query; these three return a `pyarrow.Table`. `context()` and `describe()` return text. Print the object to see what it offers ([posit-dev/commons#459](https://github.com/posit-dev/commons/issues/459)).
- `Agent(mode="trusted only")` makes an agent that answers only with trusted calculations. It has no `run_sql` or `run_python`, shows no provenance markers, and starts no Python process, so it also works on a host that cannot sandbox one ([posit-dev/commons#407](https://github.com/posit-dev/commons/issues/407)).
- The agent can write a report as a Quarto document. It writes the document into a drawer beside the chat, and the drawer shows the document while the model writes it. The document gets its data from a `commons` object in its code cells, which run in a separate process for each document. The agent revises a document with the new `edit_artifact` tool, and each change is saved as a new version ([posit-dev/commons#472](https://github.com/posit-dev/commons/issues/472)).
- On Posit Connect, users can share a conversation, a document, a plot, or a table as static content that they own. Existing apps need no changes for this. A shared copy includes the code that made it, the date it was made, and a link back to the agent ([posit-dev/commons#517](https://github.com/posit-dev/commons/issues/517)).

### Bug fixes

- On Posit Connect, `trajectory_read(n=...)` now stops reading when it has the `n` latest conversations. It no longer downloads the whole trace history ([posit-dev/commons#546](https://github.com/posit-dev/commons/issues/546)).
- `trajectory_read()` no longer reads the spans that a model provider's SDK records for each request as extra, empty conversations.
- The provenance marker now shows when an answer ends with a table or a code block. After a list, it shows below the list ([posit-dev/commons#331](https://github.com/posit-dev/commons/issues/331)).
- The `run_sql` and `search_context` tool cards no longer show the citation request, which is text for the model. The `run_sql` card shows its query as a highlighted code block.

## 0.1.0

First release.
