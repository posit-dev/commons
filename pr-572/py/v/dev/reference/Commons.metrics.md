## Commons.metrics()


Compute governed metrics, optionally grouped and filtered.


Usage

``` python
Commons.metrics(
    metrics,
    dimensions=None,
    filters=None,
    where=None,
    arguments=None,
    source=None
)
```


[metrics](Commons.metrics.md#commons.Commons.metrics) names one metric or several, all from one table or one semantic model. Find them with [search()](Commons.search.md#commons.Commons.search). A metric on a semantic model not read yet is named `MODEL::metric`.

`dimensions` names the columns or dimensions to group by, and `filters` names governed filter definitions to apply. Each takes a name or a list of names.

`where` adds simple conditions on documented columns: a string such as `"region = 'EMEA' AND revenue > 0"`, one `(column, op, value)` triple, a list of triples, or mappings with `column`, `op`, and `value` keys. The operators are `=`, `!=`, `<`, `<=`, `>`, and `>=`, and a string may also write `!=` as `<>`. Conditions are joined by AND. In a string, a value in single quotes is compared as text and a bare number as a number.

`arguments` sets the parameters of a warehouse semantic model's metrics, and only those metrics take any. `source` names the data source, and is needed only when there are several.

Returns a `pyarrow.Table` with a column per dimension and metric. Raises a ValueError for a name that is not a governed metric, dimension, or filter; for a `where` that is not one of the shapes above or names an undocumented column; for `arguments` on metrics that take none; and for a missing or unknown `source`.
