"""Splits a document into prose and cells, and finds the code to run.

This works on a document that is still arriving, so it also tells which pieces
are complete. The code to run is each cell and inline expression in document
order, up to the first cell that has not finished arriving.

pkg-r/R/artifact-knit.R splits R documents the same way, and
tests/shared/artifact-segment.json pins what both must agree on.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

__all__ = [
    "INLINE_PATTERN",
    "artifact_units",
    "segment_artifact_body",
    "unclosed_cell",
]

# Quarto's inline expression for a non-R engine: `{python} expr`.
INLINE_PATTERN = re.compile(r"`\{python\} ([^`]+)`")
CELL_OPEN = re.compile(r"^(`{3,})[ \t]*\{([A-Za-z][A-Za-z0-9_]*)([^}]*)\}[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_DIV_OPEN = re.compile(r"^:{3,}[ \t]*\S")
_DIV_CLOSE = re.compile(r"^:{3,}[ \t]*$")
_LABEL_OPTION = re.compile(r"^#\|[ \t]*label:")


def segment_artifact_body(body: str, complete: bool = True) -> list[dict[str, Any]]:
    """Split ``body`` into prose blocks and cells.

    Prose blocks are separated by blank lines, keeping fenced code and
    ``:::`` divs whole. A piece is complete once what follows it has
    arrived; only the last piece of an unfinished stream is not.
    """
    lines = body.split("\n")
    n = len(lines)
    ends_line = complete or body.endswith("\n")

    def line_done(i: int) -> bool:
        return i < n - 1 or ends_line

    pieces: list[dict[str, Any]] = []
    prose: list[str] = []
    fence: str | None = None
    divs = 0

    def flush(done: bool) -> None:
        if any(line.strip() for line in prose):
            pieces.append({"kind": "prose", "text": "\n".join(prose), "complete": done})
        prose.clear()

    i = 0
    while i < n:
        line = lines[i]
        open_ = CELL_OPEN.match(line)
        if open_ and fence is None and line_done(i):
            flush(True)
            close = re.compile(f"^`{{{len(open_.group(1))},}}[ \t]*$")
            j = i + 1
            while j < n and not (close.match(lines[j]) and line_done(j)):
                j += 1
            cell_lines = lines[i : min(j, n - 1) + 1]
            pieces.append(
                {
                    "kind": "cell",
                    "text": "\n".join(cell_lines),
                    "engine": open_.group(2),
                    "label": cell_label(open_.group(3), cell_lines),
                    "complete": j < n,
                }
            )
            i = j + 1
            continue
        before = fence
        fence = fence_after(line, fence)
        if before is None and fence is None:
            if _DIV_OPEN.match(line):
                divs += 1
            elif _DIV_CLOSE.match(line):
                divs = max(0, divs - 1)
        if not line.strip() and fence is None and divs == 0:
            flush(line_done(i))
        else:
            prose.append(line)
        i += 1
    flush(complete)
    return pieces


def cell_label(header: str, lines: Sequence[str]) -> str | None:
    """A cell's label, from its header or its ``#| label:`` option."""
    label = header.split(",", 1)[0].strip()
    if label and "=" not in label:
        return label
    for line in lines:
        if _LABEL_OPTION.match(line):
            return _LABEL_OPTION.sub("", line, count=1).strip()
    return None


def fence_after(line: str, fence: str | None) -> str | None:
    """The fence open after ``line``, given ``fence``, the one open before it.

    A fence closes only on the same character, at least as long as the run
    that opened it, with nothing after it.
    """
    match = _FENCE.match(line)
    if match is None:
        return fence
    run, rest = match.group(1), match.group(2)
    if fence is None:
        return None if run[0] == "`" and "`" in rest else run
    if run[0] == fence[0] and len(run) >= len(fence) and not rest.strip():
        return None
    return fence


def fenced_lines(lines: Sequence[str]) -> list[bool]:
    """Whether each line is part of fenced code, its fences included."""
    out = []
    fence: str | None = None
    for line in lines:
        before = fence
        fence = fence_after(line, fence)
        out.append(before is not None or fence is not None)
    return out


def inline_matches(text: str) -> list[re.Match[str]]:
    """The inline expressions in prose ``text`` outside fenced code.

    Each run of lines outside a fence is searched on its own, so an
    expression can neither start in fenced code nor reach into it.
    """
    lines = text.split("\n")
    regions: list[tuple[int, int]] = []
    start = 0
    for line, fenced in zip(lines, fenced_lines(lines)):
        end = start + len(line)
        if not fenced:
            if regions and regions[-1][1] == start - 1:
                regions[-1] = (regions[-1][0], end)
            else:
                regions.append((start, end))
        start = end + 1
    return [
        match
        for first, last in regions
        for match in INLINE_PATTERN.finditer(text, first, last)
    ]


def artifact_units(pieces: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The code units, cells and inline expressions, in document order.

    Units run in order, so the sequence stops at the first cell that
    hasn't finished arriving.
    """
    units: list[dict[str, Any]] = []
    ordinal = 0
    for p, piece in enumerate(pieces):
        if piece["kind"] == "cell":
            if not piece["complete"]:
                break
            ordinal += 1
            units.append(
                {
                    "kind": "cell",
                    "text": piece["text"],
                    "engine": piece["engine"],
                    "label": piece["label"],
                    "ordinal": ordinal,
                    "piece": p,
                }
            )
        else:
            units.extend(
                {"kind": "inline", "text": match.group(1), "piece": p}
                for match in inline_matches(piece["text"])
            )
    return units


def _attach_units(
    pieces: list[dict[str, Any]], units: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Each piece with the indexes of the units whose results it shows."""
    attached = [{**piece, "units": []} for piece in pieces]
    for i, unit in enumerate(units):
        piece = attached[unit["piece"]]
        if piece["kind"] == "cell":
            piece["unit"] = i
        else:
            piece["units"].append(i)
    return attached


def _substitute_inline(text: str, values: Sequence[str]) -> str:
    """``text`` with its first ``len(values)`` inline expressions replaced."""
    out = []
    end = 0
    for match, value in zip(inline_matches(text), values):
        out += [text[end : match.start()], value]
        end = match.end()
    return "".join(out) + text[end:]


def cell_code(text: str) -> str:
    """The code inside a cell, without its fences."""
    lines = text.split("\n")[1:]
    if lines and re.match(r"^`{3,}[ \t]*$", lines[-1]):
        lines = lines[:-1]
    return "\n".join(lines)


def unclosed_cell(pieces: Sequence[dict[str, Any]]) -> int | None:
    """The ordinal of the cell a finished document never closed, if any."""
    cells = [piece for piece in pieces if piece["kind"] == "cell"]
    for ordinal, piece in enumerate(cells, start=1):
        if not piece["complete"]:
            return ordinal
    return None
