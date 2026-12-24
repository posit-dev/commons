## Commons.describe()


Describe a table or semantic model, as text.


Usage

``` python
Commons.describe(
    table,
    source=None,
)
```


`source` names the data source, and is needed only when there are several. Raises a ValueError for an unknown table, or a missing or unknown `source`.
