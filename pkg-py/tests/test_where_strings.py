"""How the commons object reads a `where` string into conditions.

A person writes `where` by hand in either package, so both must read the same
string as the same conditions. tests/shared/where-strings.json pins the
grammar for both.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from commons import Commons, data_source
from commons._commons import parse_where

from ._shared import load_shared_fixture

FIXTURE = load_shared_fixture("where-strings")


def cases(*keys: str) -> list[dict[str, Any]]:
    # An empty section would collect zero cases and the runner would pass.
    found = FIXTURE
    for key in keys:
        found = found[key]
    assert found, keys
    return found


@pytest.mark.parametrize("case", cases("parse"), ids=lambda case: case["name"])
def test_a_where_string_parses_to_triples(case: dict[str, Any]) -> None:
    assert parse_where(case["where"]) == case["triples"]


@pytest.mark.parametrize("case", cases("invalid"), ids=lambda case: case["name"])
def test_a_malformed_where_string_is_refused(case: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="`where` must be simple conditions"):
        parse_where(case["where"])


@pytest.mark.parametrize(
    "case", cases("metrics", "cases"), ids=lambda case: case["name"]
)
def test_a_where_string_filters_the_metrics_it_runs(
    case: dict[str, Any], tmp_path: Path
) -> None:
    """The parsed quoting reaches the SQL, so the totals match the fixture."""
    spec = FIXTURE["metrics"]
    dictionary = tmp_path / "data-dict.yaml"
    dictionary.write_text(spec["dictionary"], encoding="utf-8")
    items = pd.DataFrame(spec["rows"])
    built = Commons(data_sources=data_source(items=items, dictionary=dictionary))

    result = built.metrics("total", where=case["where"])

    assert result.column("total").to_pylist() == [case["total"]]
