"""How a document's source is validated and edited.

A model must not reach Quarto options that run code, and an edit must change
exactly the text it names. tests/shared/artifact-edit.json pins both for this
package and the R one.
"""

from __future__ import annotations

from typing import Any

import pytest

from commons._artifacts._document import (
    ARTIFACT_ALLOWED_KEYS,
    ArtifactInvalid,
    apply_artifact_edit,
    parse_artifact_document,
    split_artifact_source,
)

from ._shared import load_shared_fixture

SPEC: dict[str, Any] = load_shared_fixture("artifact-edit")


def test_the_allowed_keys_match_the_shared_fixture() -> None:
    assert SPEC["edits"]
    assert SPEC["documents"]
    assert list(ARTIFACT_ALLOWED_KEYS) == SPEC["allowed_keys"]


@pytest.mark.parametrize("case", SPEC["edits"], ids=lambda case: case["name"])
def test_edits_match_the_shared_cases(case: dict[str, Any]) -> None:
    def run() -> str:
        return apply_artifact_edit(
            case["source"],
            case["old_string"],
            case["new_string"],
            case.get("replace_all", False),
        )

    if "error" in case:
        with pytest.raises(ArtifactInvalid) as raised:
            run()
        assert raised.value.slug == case["error"]
    else:
        assert run() == case["expected"]


@pytest.mark.parametrize("case", SPEC["documents"], ids=lambda case: case["name"])
def test_documents_are_validated_as_the_shared_cases_say(case: dict[str, Any]) -> None:
    if "error" in case:
        with pytest.raises(ArtifactInvalid) as raised:
            parse_artifact_document(case["source"])
        assert raised.value.slug == case["error"]
    else:
        document = parse_artifact_document(case["source"])
        assert document.frontmatter == case["expected"]["frontmatter"]
        assert document.body == case["expected"]["body"]


STREAMED: dict[str, Any] = SPEC["streamed"]


def test_the_streamed_cases_are_not_empty() -> None:
    assert STREAMED["undecided"]
    assert STREAMED["decided"]


@pytest.mark.parametrize("prefix", STREAMED["undecided"])
def test_a_streamed_source_waits_until_frontmatter_is_decided(prefix: str) -> None:
    assert split_artifact_source(prefix, complete=False) is None


@pytest.mark.parametrize("case", STREAMED["decided"], ids=lambda case: case["source"])
def test_a_streamed_source_splits_once_it_can_tell(case: dict[str, Any]) -> None:
    split = split_artifact_source(case["source"], complete=case["complete"])
    assert split == (case["yaml"], case["body"])


@pytest.mark.parametrize("tag", ["!!int", "!!bool", "!!float", "!!timestamp"])
def test_a_yaml_tag_whose_value_cannot_be_built_is_invalid_yaml(tag: str) -> None:
    # PyYAML raises ValueError, KeyError, or AttributeError for these.
    with pytest.raises(ArtifactInvalid) as raised:
        parse_artifact_document(f"---\ntitle: {tag} nope\n---\nBody.\n")
    assert raised.value.slug == "invalid_yaml"
