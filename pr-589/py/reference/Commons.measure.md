## Commons.measure()


Run a measure and return what it returns.


Usage

``` python
Commons.measure(
    name,
    arguments=None,
)
```


`arguments` is a mapping of argument name to value, or the same as a JSON object. A measure that asks for a source's connection receives it without being given it here. The value is returned as the measure returned it, including a `ContentToolResult` a measure builds for its own display.

Raises a ValueError if no measure has this name or an argument does not fit the measure's schema.
