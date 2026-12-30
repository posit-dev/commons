## Commons


A team's trusted calculations and context, callable without a model.


Usage

``` python
Commons(
    *,
    data_sources,
    semantic_layer=None,
    context_layer=None,
    instructions=None
)
```


[Commons](Commons.md#commons.Commons) gathers data sources, a semantic layer, and a context layer into one object. Code can call its methods directly, and [Agent](Agent.md#commons.Agent) builds an agent around it.

`data_sources` is a [DataSource](DataSource.md#commons.DataSource), or a mapping of name to [DataSource](DataSource.md#commons.DataSource); a measure can take a named source's connection as an argument named after it. `instructions` is extra text, as a string or the path to a text or Markdown file. It is shown at the end of the object's overview, and an agent places it under an `## Additional instructions` heading at the end of its system prompt.

The methods:

- `search(query)` searches trusted calculations.
- `measure(name, arguments)` runs a measure and returns what it returns.
- `metrics(metrics, dimensions, filters, where, arguments, source)` computes governed metrics. `where` takes simple conditions on documented columns, either as a string like `"project = 'chatlas' AND date >= '2026-06-01'"` or as a list of `(column, op, value)` triples.
- `calculation(name, arguments, source)` runs an exact trusted query.
- `context(query)` searches trusted context.
- `describe(table, source)` describes a table.
- `run_sql(query, source)` runs a read-only query. Governed definitions can be written as `{name}` tokens (or `{table::name}` when qualification is needed), and each expands to its compiled SQL before the query runs.

[metrics()](Commons.metrics.md#commons.Commons.metrics), [calculation()](Commons.calculation.md#commons.Commons.calculation), and [run_sql()](Commons.run_sql.md#commons.Commons.run_sql) return a `pyarrow.Table`; call its `to_pandas()` or pass it to `polars.from_arrow()` for a data frame. [run_sql()](Commons.run_sql.md#commons.Commons.run_sql) refuses queries that write, but that check is not a security boundary: code running in the same process can reach the connections behind the object. Connect with a read-only role.

Construction raises a TypeError if an argument is given by position, `data_sources` is neither a [DataSource](DataSource.md#commons.DataSource) nor a mapping, an entry of `data_sources` is not a [DataSource](DataSource.md#commons.DataSource), or a layer is not the layer its argument claims; a ValueError if `data_sources` names no source or a measure asks for an injection no named source can fill; and a FileNotFoundError if `instructions` names a file that does not exist.

`Commons(client, ...)`, the form before commons 0.2.0, is deprecated. It returns an [Agent](Agent.md#commons.Agent) with a `FutureWarning`; use [Agent](Agent.md#commons.Agent) instead. The agent it returns is not an instance of [Commons](Commons.md#commons.Commons), so an `isinstance` check fails, and a subclass of [Commons](Commons.md#commons.Commons) called this way returns a plain [Agent](Agent.md#commons.Agent). mypy reports this form as an error.
