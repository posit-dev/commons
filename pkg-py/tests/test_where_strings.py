"""How the commons object reads a `where` string into conditions.

A person writes `where` by hand in either package, so both must read the same
string as the same conditions. tests/shared/where-strings.json pins the
grammar for both.
"""

from __future__ import annotations

from typing import Any

import pytest

from commons._commons import parse_where

from ._shared import load_shared_fixture

FIXTURE = load_shared_fixture("where-strings")


@pytest.mark.parametrize("case", FIXTURE["parse"], ids=lambda case: case["name"])
def test_a_where_string_parses_to_triples(case: dict[str, Any]) -> None:
    assert parse_where(case["where"]) == case["triples"]


@pytest.mark.parametrize("case", FIXTURE["invalid"], ids=lambda case: case["name"])
def test_a_malformed_where_string_is_refused(case: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="`where` must be simple conditions"):
        parse_where(case["where"])
