---
name: commons
description: >
  AI Agents for Data Analysis. Use when writing Python code that uses the commons package.
license: MIT
compatibility: Requires Python >=3.11.
---

# commons

AI Agents for Data Analysis

## Installation

```bash
pip install commons
```

## API overview

### Main functions

The commons and agent constructors, plus the building blocks for a commons.

- `Commons`: A team's trusted calculations and context, callable without a model
- `Agent`: A trustworthy agent that answers questions about its data
- `data_source`: Create a data source from an engine, a pins board, or named frames
- `semantic_layer`: Collect measures into a semantic layer
- `measure`: Mark a function as a measure
- `context_layer`: Create a context layer from text or Markdown files

### Commons Methods

Methods for the Commons class

- `Commons.__repr__`
- `Commons.search`
- `Commons.measure`
- `Commons.metrics`
- `Commons.calculation`
- `Commons.context`
- `Commons.describe`
- `Commons.run_sql`

### Agent Methods

Methods for the Agent class

- `Agent.__repr__`
- `Agent.__deepcopy__`
- `Agent.chat`
- `Agent.stream_async`
- `Agent.chat_async`
- `Agent.stream`
- `Agent.chat_structured`
- `Agent.chat_structured_async`
- `Agent.extract_data`
- `Agent.extract_data_async`
- `Agent.to_solver`
- `Agent.citation_corpus`
- `Agent.prewarm`
- `Agent.add_turn`
- `Agent.set_turns`
- `Agent.queue_restore_reminder`

### Supporting types

The objects the constructors return, and the values they carry.

- `DataSource`: Tables an agent can query, and the dictionary that describes them
- `SemanticLayer`: The trusted calculations an agent can run
- `ContextLayer`: Text that helps an agent interpret its data source
- `Measure`: A trusted calculation the agent can run
- `Injected`: Runtime representation of an annotated type
- `Tag`: How an answer was produced
- `list_tables`: The table names an agent can query on `source`

### DataSource Methods

Methods for the DataSource class

- `DataSource.from_frames`
- `DataSource.from_engine`
- `DataSource.from_board`
- `DataSource.query`
- `DataSource.ensure_loaded`
- `DataSource.ensure_tables_loaded`
- `DataSource.dialect`

### Reading logged conversations

Read back the conversations an agent logged with `log=True`.

- `trajectory_read`: Read the conversations an agent logged with `log=True`
- `Trajectory`: One logged conversation
- `Exchange`: One exchange of a conversation: a user's question and the turns that answer it
- `CitationDecision`: One citation in an answer, and whether its quote was verified

### Shiny UI and server

Put a commons agent inside of an interactive chat app. Needs the `shiny` extra.

- `ui.app`
- `ui.server`
- `ui.theme`
- `ui.commons_chat_dependency`
- `ui.asset_base_url`

## Resources

- [Full documentation](https://posit-dev.github.io/commons/py/)
- [llms.txt](llms.txt) — Indexed API reference for LLMs
- [llms-full.txt](llms-full.txt) — Comprehensive documentation for LLMs
