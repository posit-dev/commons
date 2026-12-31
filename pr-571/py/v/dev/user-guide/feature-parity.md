# Feature parity with the R package

While both Python and R packages are first-class implementations of `commons`, the R implementation was developed first, and the Python package does not yet implement everything the R package does. This page lists the gaps that remain as of the current version and what a Python agent does instead.

| R-only feature | What a Python agent does instead |
|----|----|
| A restored conversation shows citations as asides and documents as links | Shows the citation and document markup written by the model |
| Sharing a conversation to Posit Connect | No equivalent yet ([\#517](https://github.com/posit-dev/commons/issues/517)); documents, plots, and tables can be shared |

This page will shrink (and eventually disappear) as the Python package matures.
