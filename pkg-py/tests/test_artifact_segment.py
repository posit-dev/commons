"""A streaming document splits into pieces and code units as the shared cases say.

The pieces decide what the view shows while a document arrives, and the units
decide which code runs and in what order, so both packages must split a
document the same way.
"""

from __future__ import annotations

from typing import Any

import pytest

from commons._artifacts._segment import (
    artifact_units,
    segment_artifact_body,
    unclosed_cell,
)

from ._shared import load_shared_fixture

SPEC: dict[str, Any] = load_shared_fixture("artifact-segment")


def fill(text: str) -> str:
    return (
        text.replace("{{engine}}", "python")
        .replace("{{other}}", "r")
        .replace("{{other_inline}}", "r")
        .replace("{{inline}}", "{python}")
    )


def test_the_fixture_has_cases() -> None:
    assert SPEC["cases"]


@pytest.mark.parametrize("case", SPEC["cases"], ids=lambda case: case["name"])
def test_documents_split_as_the_shared_cases_say(case: dict[str, Any]) -> None:
    pieces = segment_artifact_body(fill(case["body"]), complete=case["complete"])

    def shape(piece: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {"kind": piece["kind"]}
        if piece["kind"] == "cell":
            out["engine"] = fill(piece["engine"])
            out["label"] = piece["label"]
        out["complete"] = piece["complete"]
        return out

    assert [shape(p) for p in pieces] == [shape(p) for p in case["pieces"]]
    units = [{"kind": u["kind"], "text": u["text"]} for u in artifact_units(pieces)]
    assert units == [
        {"kind": u["kind"], "text": fill(u["text"])} for u in case["units"]
    ]
    if "unclosed_cell" in case:
        assert unclosed_cell(pieces) == case["unclosed_cell"]
