# Feature parity with the R package

While both Python and R packages are first-class implementations of `commons`, the R implementation was developed first, and the Python package does not yet implement everything the R package does. This page lists the gaps that remain as of the current version and what a Python agent does instead.

| R-only feature | What a Python agent does instead |
|----|----|
| Reports shown in the chat's drawer | Saves each report version as a Quarto document and its rendered HTML in a temporary directory, which is deleted when the agent is garbage collected or Python exits, with no drawer to show it in the chat |
| Sharing a conversation, document, plot, or table to Posit Connect | No equivalent yet ([\#517](https://github.com/posit-dev/commons/issues/517)) |

This page will shrink (and eventually disappear) as the Python package matures.
