# API Reference


## Main functions


The commons and agent constructors, plus the building blocks for a commons.


[Commons](Commons.md#commons.Commons)  
A team's trusted calculations and context, callable without a model.

[Agent](Agent.md#commons.Agent)  
A trustworthy agent that answers questions about its data.

[data_source()](data_source.md#commons.data_source)  
Create a data source from an engine, a pins board, or named frames.

[semantic_layer()](semantic_layer.md#commons.semantic_layer)  
Collect measures into a semantic layer.

[measure()](measure.md#commons.measure)  
Mark a function as a measure.

[context_layer()](context_layer.md#commons.context_layer)  
Create a context layer from text or Markdown files.


## Commons Methods


Methods for the Commons class


[Commons.__repr__()](Commons.__repr__.md#commons.Commons.__repr__)  

[Commons.search()](Commons.search.md#commons.Commons.search)  
Search trusted calculations, and say how to run each one found.

[Commons.measure()](Commons.measure.md#commons.Commons.measure)  
Run a measure and return what it returns.

[Commons.metrics()](Commons.metrics.md#commons.Commons.metrics)  
Compute governed metrics, optionally grouped and filtered.

[Commons.calculation()](Commons.calculation.md#commons.Commons.calculation)  
Run an exact trusted query, a warehouse model's verified query.

[Commons.context()](Commons.context.md#commons.Commons.context)  
Search trusted context: the context layer and each source's prose.

[Commons.describe()](Commons.describe.md#commons.Commons.describe)  
Describe a table or semantic model, as text.

[Commons.run_sql()](Commons.run_sql.md#commons.Commons.run_sql)  
Run a read-only query, with governed definitions expanded.


## Agent Methods


Methods for the Agent class


[Agent.__repr__()](Agent.__repr__.md#commons.Agent.__repr__)  

[Agent.__deepcopy__()](Agent.__deepcopy__.md#commons.Agent.__deepcopy__)  

[Agent.chat()](Agent.chat.md#commons.Agent.chat)  
Ask a question and wait for the whole answer.

[Agent.stream_async()](Agent.stream_async.md#commons.Agent.stream_async)  
Ask a question and stream the answer as it arrives.

[Agent.chat_async()](Agent.chat_async.md#commons.Agent.chat_async)  

[Agent.stream()](Agent.stream.md#commons.Agent.stream)  

[Agent.chat_structured()](Agent.chat_structured.md#commons.Agent.chat_structured)  

[Agent.chat_structured_async()](Agent.chat_structured_async.md#commons.Agent.chat_structured_async)  

[Agent.extract_data()](Agent.extract_data.md#commons.Agent.extract_data)  

[Agent.extract_data_async()](Agent.extract_data_async.md#commons.Agent.extract_data_async)  

[Agent.to_solver()](Agent.to_solver.md#commons.Agent.to_solver)  

[Agent.citation_corpus()](Agent.citation_corpus.md#commons.Agent.citation_corpus)  
The trusted text this agent's citations are verified against.

[Agent.prewarm()](Agent.prewarm.md#commons.Agent.prewarm)  
Build the caches the first question would otherwise pay for.

[Agent.add_turn()](Agent.add_turn.md#commons.Agent.add_turn)  
Add a turn, restarting the citation request if a person spoke.

[Agent.set_turns()](Agent.set_turns.md#commons.Agent.set_turns)  
Replace the conversation, dropping any reminder queued for it.

[Agent.queue_restore_reminder()](Agent.queue_restore_reminder.md#commons.Agent.queue_restore_reminder)  
Tell the next turn that the session behind its history is gone.


## Supporting types


The objects the constructors return, and the values they carry.


[DataSource](DataSource.md#commons.DataSource)  
Tables an agent can query, and the dictionary that describes them.

[SemanticLayer](SemanticLayer.md#commons.SemanticLayer)  
The trusted calculations an agent can run.

[ContextLayer](ContextLayer.md#commons.ContextLayer)  
Text that helps an agent interpret its data source.

[Measure](Measure.md#commons.Measure)  
A trusted calculation the agent can run.

[Injected](Injected.md#commons.Injected)  

[Tag](Tag.md#commons.Tag)  
How an answer was produced.

[list_tables()](list_tables.md#commons.list_tables)  
The table names an agent can query on `source`.


## DataSource Methods


Methods for the DataSource class


[DataSource.from_frames()](DataSource.from_frames.md#commons.DataSource.from_frames)  
Load named data frames into a locked-down in-process DuckDB.

[DataSource.from_engine()](DataSource.from_engine.md#commons.DataSource.from_engine)  
Query a caller's database directly. Nothing is copied.

[DataSource.from_board()](DataSource.from_board.md#commons.DataSource.from_board)  
Expose a pins board's pins as tables, each read on first use.

[DataSource.query()](DataSource.query.md#commons.DataSource.query)  
Run one read-only statement, rejecting anything else first.

[DataSource.ensure_loaded()](DataSource.ensure_loaded.md#commons.DataSource.ensure_loaded)  
Read every pin this source has not read yet.

[DataSource.ensure_tables_loaded()](DataSource.ensure_tables_loaded.md#commons.DataSource.ensure_tables_loaded)  
Read the pins behind `tables` that this source has not read yet.

[DataSource.dialect()](DataSource.dialect.md#commons.DataSource.dialect)  
A hint for the system prompt, not a contract.


## Reading logged conversations


Read back the conversations an agent logged with `log=True`.


[trajectory_read()](trajectory_read.md#commons.trajectory_read)  
Read the conversations an agent logged with `log=True`.

[Trajectory](Trajectory.md#commons.Trajectory)  
One logged conversation.

[Exchange](Exchange.md#commons.Exchange)  
One exchange of a conversation: a user's question and the turns that answer it.

[CitationDecision](CitationDecision.md#commons.CitationDecision)  
One citation in an answer, and whether its quote was verified.


## Shiny UI and server


Put a commons agent inside of an interactive chat app. Needs the `shiny` extra.


[ui.app()](ui.app.md#commons.ui.app)  
Build a complete app around a commons agent.

[ui.server()](ui.server.md#commons.ui.server)  
Wire a commons agent to the chat element `id` on the page.

[ui.theme()](ui.theme.md#commons.ui.theme)  
Build the theme a commons chat page uses.

[ui.commons_chat_dependency()](ui.commons_chat_dependency.md#commons.ui.commons_chat_dependency)  
The dependency serving the chat script, stylesheet and icons.

[ui.asset_base_url()](ui.asset_base_url.md#commons.ui.asset_base_url)  
The URL the assets are served under on a page.
