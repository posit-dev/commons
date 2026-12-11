## Commons.calculation()


Run an exact trusted query, a warehouse model's verified query.


Usage

``` python
Commons.calculation(
    name,
    arguments=None,
    source=None,
)
```


`name` is the query's name, or `MODEL::name` when several models have one by that name. Verified queries take no `arguments`. `source` names the data source, and is needed only when there are several.

Returns a `pyarrow.Table`. Raises a ValueError for an unknown or ambiguous name, for any argument, and for a missing or unknown `source`.
