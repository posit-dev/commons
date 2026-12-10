## Commons.run_sql()


Run a read-only query, with governed definitions expanded.


Usage

``` python
Commons.run_sql(
    query,
    source=None,
)
```


A `{name}` token, or `{table::name}` when the name is on several tables, expands to the definition's compiled SQL before the query runs. `source` names the data source, and is needed only when there are several.

Returns a `pyarrow.Table`. Raises a ValueError for a query that writes, for more than one statement, for an unknown token, and for a missing or unknown `source`.
