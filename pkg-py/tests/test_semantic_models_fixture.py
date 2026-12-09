"""The semantic model registry and resolution contract both packages consume.

The R suite runs the same cases from the same file. See tests/shared/README.md.
"""

import re
from dataclasses import asdict
from typing import Any

import pytest

from commons._definitions import ExportRecord
from commons._semantic_models import (
    member_key,
    metric_origin,
    resolve_filters,
    resolve_members,
    semantic_registry,
)

from ._semantic_fixture import assert_fixture_error, fixture_source
from ._shared import load_shared_fixture, method_form

SPEC = load_shared_fixture("semantic-models")


def cases(section: str, key: str = "cases") -> list[dict[str, Any]]:
    # An empty section would collect zero cases and the runner would pass.
    found = SPEC[section][key]
    assert found, section
    return found


def _members():
    source = fixture_source(SPEC["models"]["values"])
    return semantic_registry({"warehouse": source}).members


def _definition(spec: dict[str, Any]) -> ExportRecord:
    return ExportRecord(
        name=spec["name"],
        table=spec["table"],
        source="warehouse",
        kind=spec["kind"],
        type="number",
        expression="SUM(revenue)",
        label=None,
        description=None,
        details=None,
        columns=["revenue"],
        definitions=[],
        sql="sum(revenue)",
        target="SQL(duckdb)",
        notes=[],
        mixed_grain=False,
    )


def test_registry_lists_the_members() -> None:
    expected = SPEC["registry"]["members"]
    assert expected
    assert [asdict(row) for row in _members()] == expected


@pytest.mark.parametrize(
    "case", cases("resolution"), ids=lambda c: f"{c['kind']}-{','.join(c['names'])}"
)
def test_resolution(case: dict[str, Any]) -> None:
    members = _members()

    def resolve():
        if case["kind"] == "filter":
            return resolve_filters(case["names"], members)
        return resolve_members(case["names"], members, case["kind"])

    if "error" in case["expected"]:
        with pytest.raises(ValueError) as raised:
            resolve()
        assert_fixture_error(raised.value, case["expected"])
        return
    assert [member_key(row) for row in resolve()] == case["expected"]["keys"]


@pytest.mark.parametrize("case", cases("metric_origin"), ids=lambda c: c["name"])
def test_metric_origin(case: dict[str, Any]) -> None:
    definitions = [_definition(spec) for spec in SPEC["models"]["definitions"]]
    members = _members()
    if case.get("empty"):
        definitions, members = [], []
    unread = case.get("unread", [stub["label"] for stub in SPEC["models"]["stubs"]])
    methods = case.get("methods", False)
    if "error" in case["expected"]:
        with pytest.raises(ValueError) as raised:
            metric_origin(case["name"], definitions, members, unread, methods)
        expected = case["expected"]
        if methods:
            expected = {
                **expected,
                "mentions": [method_form(text) for text in expected["mentions"]],
            }
        assert_fixture_error(raised.value, expected)
        return
    assert (
        metric_origin(case["name"], definitions, members, unread, methods)
        == case["expected"]["origin"]
    )


@pytest.mark.parametrize("case", cases("pool_text"), ids=lambda c: c["query"])
def test_pool_text(case: dict[str, Any]) -> None:
    from commons._definitions import Registry
    from commons._pool import search_pool_text

    source = fixture_source(SPEC["models"]["values"], stubs=SPEC["models"]["stubs"])
    semantic = semantic_registry({"warehouse": source})
    text = search_pool_text(
        {}, Registry(), case["query"], tuple(case["source_names"]), semantic=semantic
    )
    assert text == case["text"]


@pytest.mark.parametrize(
    "case", cases("pool_text", "methods_cases"), ids=lambda c: c["query"]
)
def test_pool_text_names_the_object_methods(case: dict[str, Any]) -> None:
    """The commons object's `search()` says how to run each hit as a method.

    A person or coding agent reading it calls `.metrics()` or `.calculation()`
    on the object, where an agent's model calls a tool.
    """
    from commons._definitions import Registry
    from commons._pool import search_pool_text

    source = fixture_source(SPEC["models"]["values"], stubs=SPEC["models"]["stubs"])
    semantic = semantic_registry({"warehouse": source})
    text = search_pool_text(
        {},
        Registry(),
        case["query"],
        tuple(case["source_names"]),
        semantic=semantic,
        methods=True,
    )
    assert text == method_form(case["text"])


@pytest.mark.parametrize("case", cases("overview"), ids=lambda c: c["name"])
def test_the_overview_matches_the_shared_contract(case: dict[str, Any]) -> None:
    """Printing a commons object lists what it offers and which methods apply.

    A coding agent reads this overview to learn how to use the object, so
    both packages must say the same thing about the same sources.
    """
    from commons import Commons

    models = SPEC["models"]["values"] if case["models"] else []
    source = fixture_source(
        [] if case.get("models_after") else models,
        stubs=SPEC["models"]["stubs"] if case["stubs"] else None,
    )
    built = Commons(data_sources={"warehouse": source} if case["named"] else source)
    then = case.get("then", {})
    # Run once before the models are added, so anything cached is stale after.
    for query in then.get("search", []):
        built.search(query["query"])
    for query in then.get("context", []):
        built.context(query["query"])
    if case.get("models_after"):
        source.semantic_models.update(fixture_source(models).semantic_models)
    for query in then.get("search", []):
        assert_mentions(built.search(query["query"]), query["mentions"])
    for query in then.get("context", []):
        assert_mentions(built.context(query["query"]), query["mentions"])
    lines = repr(built).splitlines()
    signature = re.compile(r"^  \.(\w+)\(")
    assert [line for line in lines if not signature.match(line)] == [
        method_form(line) for line in case["lines"]
    ]
    assert [
        match.group(1) for line in lines if (match := signature.match(line))
    ] == case["methods"]


def assert_mentions(text: str, mentions: list[str]) -> None:
    for mention in mentions:
        assert method_form(mention) in text, (mention, text)


def test_an_agent_sees_the_models_read_before_it_is_built() -> None:
    """An agent built after a model is read uses the object's current context.

    Agents and the commons object read one source, so an agent must not
    start from the context the object had when it was built.
    """
    from commons import Agent, Commons

    from ._provider import scripted_chat

    source = fixture_source([], stubs=SPEC["models"]["stubs"])
    built = Commons(data_sources={"warehouse": source})
    source.semantic_models.update(
        fixture_source(SPEC["models"]["values"]).semantic_models
    )
    agent = Agent(scripted_chat(), commons=built)

    assert agent._context_layer is not None
    assert agent._context_layer is built._context_layer
    after = next(c for c in cases("overview") if c.get("models_after"))
    query = after["then"]["context"][0]
    hits = "\n".join(agent._context_layer.search(query["query"]))
    for mention in query["mentions"]:
        assert mention in hits


def test_pool_text_for_an_empty_pool() -> None:
    from commons._definitions import Registry
    from commons._pool import search_pool_text

    empty = semantic_registry({"warehouse": fixture_source([])})
    assert (
        search_pool_text({}, Registry(), "revenue", semantic=empty)
        == SPEC["pool_text"]["empty"]
    )


@pytest.mark.parametrize("case", cases("call_metrics"), ids=lambda c: c["name"])
def test_refused_call_metrics(case: dict[str, Any]) -> None:
    import json

    from commons._definitions import Registry
    from commons._pool import call_metrics

    source = fixture_source(SPEC["models"]["values"])
    registry = Registry([_definition(spec) for spec in SPEC["models"]["definitions"]])
    with pytest.raises(ValueError) as raised:
        call_metrics(
            registry,
            source,
            "warehouse",
            None,
            metrics=case["metrics"],
            dimensions=case.get("dimensions"),
            arguments=json.loads(case.get("arguments", "{}")),
        )
    assert_fixture_error(raised.value, case["expected"])


@pytest.mark.parametrize("case", cases("description_text"), ids=lambda c: c["model"])
def test_description_text(case: dict[str, Any]) -> None:
    from commons._semantic_models import SemanticDescription, description_text

    models = fixture_source(SPEC["models"]["values"]).semantic_models
    model = models.get(case["model"])
    stubs = {stub["label"]: stub for stub in SPEC["models"]["stubs"]}
    described = SemanticDescription(
        name=case["model"],
        kind="snowflake_semantic_view",
        description=(
            model.description
            if model is not None
            else stubs[case["model"]]["description"]
        ),
        model=model,
        error=ValueError(case["error"]) if "error" in case else None,
    )
    assert description_text(described) == case["text"]


@pytest.mark.parametrize("case", cases("first_touch"), ids=lambda c: c["table"])
def test_first_touch(case: dict[str, Any]) -> None:
    from commons._catalog import Relation
    from commons._data_source import TableId
    from commons._semantic_models import SemanticModel, semantic_first_touch

    section = SPEC["first_touch"]
    source = fixture_source([])
    source.relations = {
        label: Relation(
            id=TableId(**relation["id"]),
            identity=TableId(**relation["identity"])
            if "identity" in relation
            else None,
        )
        for label, relation in section["relations"].items()
    }
    source.semantic_models = {
        model["label"]: SemanticModel(
            id=TableId(catalog="ANALYTICS", schema="PUBLIC", table=model["label"]),
            name=model["label"],
            backend="snowflake_semantic_view",
            dependencies=[TableId(**d) for d in model["dependencies"]],
            first_touch=model["context"],
        )
        for model in section["models"]
    }
    assert semantic_first_touch(source, case["table"]) == case["expected"]


def test_calculation_keys() -> None:
    from commons._semantic_models import calculations_registry

    source = fixture_source(SPEC["models"]["values"])
    keys = [c.key for c in calculations_registry({"warehouse": source})]
    assert keys == SPEC["calculations"]["keys"]


@pytest.mark.parametrize(
    "case", cases("calculations"), ids=lambda c: f"{c['source']}-{c['name']}"
)
def test_calculation_resolution(case: dict[str, Any]) -> None:
    from commons._semantic_models import calculations_registry, resolve_calculation

    source = fixture_source(SPEC["models"]["values"])
    calculations = calculations_registry({"warehouse": source})
    if "error" in case["expected"]:
        with pytest.raises(ValueError) as raised:
            resolve_calculation(calculations, case["name"], case["source"])
        assert_fixture_error(raised.value, case["expected"])
        return
    found = resolve_calculation(calculations, case["name"], case["source"])
    assert found.key == case["expected"]["key"]
