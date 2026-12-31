# Feature parity with the R package

While both Python and R packages are first-class implementations of `commons`, the R implementation was developed first, and the Python package does not yet implement everything the R package does. This page lists the gaps that remain as of the current version and what a Python agent does instead.

| R-only feature | What a Python agent does instead |
|----|----|
| A conversation restored with `chat.enable_bookmarking()` shows provenance markers, citations as asides, and documents as links | Shows them in a conversation restored from the chat's history. With `chat.enable_bookmarking()`, shows the citation and document markup written by the model, and no markers |

This page will shrink (and eventually disappear) as the Python package matures.
