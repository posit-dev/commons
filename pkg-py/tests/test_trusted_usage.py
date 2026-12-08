"""What a trusted-only agent is told about using each governed definition.

The agent has no SQL tool, so this guidance is all it has to decide whether a
definition can answer the question. tests/shared/trusted-usage.json pins it
for both packages.
"""

from __future__ import annotations

from typing import Any

import pytest

from commons._definitions import ExportRecord
from commons._pool import trusted_usage

from ._shared import load_shared_fixture

CASES = load_shared_fixture("trusted-usage")["cases"]


def _record(case: dict[str, Any]) -> ExportRecord:
    return ExportRecord(
        name="total_revenue",
        table="sales",
        source="sales_db",
        kind=case["kind"],
        type="number",
        expression="SUM(revenue)",
        label=None,
        description=None,
        details=None,
        columns=["revenue"],
        definitions=[],
        sql="SUM(revenue)",
        target="SQL(duckdb)",
        mixed_grain=case["mixed_grain"],
        notes=[],
    )


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["name"])
def test_trusted_usage(case: dict[str, Any]) -> None:
    got = trusted_usage(_record(case), case["table_has_metrics"], case["methods"])

    assert got == case["expected"].replace("{m}", ".")
