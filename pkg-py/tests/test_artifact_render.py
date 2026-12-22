"""A document's HTML keeps and drops what the shared cases say.

The model writes a document's Markdown and raw HTML, so both packages must
remove the same tags that navigate the reader away or take over the page,
and convert the same callouts, whichever Markdown renderer they use.
"""

from __future__ import annotations

from typing import Any

import pandas as pd
import pytest

from commons._artifacts._html import (
    _value_markdown,
    artifact_document_html,
    convert_divs,
    markdown_fragment_html,
)

from ._shared import load_shared_fixture

SPEC: dict[str, Any] = load_shared_fixture("artifact-render")


def check(html: str, case: dict[str, Any]) -> None:
    lowered = html.lower()
    for text in case["contains"]:
        assert text.lower() in lowered, text
    for text in case["excludes"]:
        assert text.lower() not in lowered, text


def test_the_fixture_has_cases() -> None:
    assert SPEC["fragments"]
    assert SPEC["tables"]
    assert SPEC["documents"]


@pytest.mark.parametrize("case", SPEC["fragments"], ids=lambda case: case["name"])
def test_fragments_render_as_the_shared_cases_say(case: dict[str, Any]) -> None:
    markdown = case["markdown"]
    if case["divs"]:
        markdown = convert_divs(markdown)
    check(markdown_fragment_html(markdown), case)


@pytest.mark.parametrize("case", SPEC["tables"], ids=lambda case: case["name"])
def test_tables_render_as_the_shared_cases_say(case: dict[str, Any]) -> None:
    frame = pd.DataFrame({case["header"]: case["cells"]})
    check(markdown_fragment_html(_value_markdown(frame)), case)


@pytest.mark.parametrize("case", SPEC["documents"], ids=lambda case: case["name"])
def test_documents_render_as_the_shared_cases_say(case: dict[str, Any]) -> None:
    check(artifact_document_html("Probe", case["pieces"]), case)
