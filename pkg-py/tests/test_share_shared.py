"""A shared copy's markup, titles, footer, code fold, stylesheets, and manifest
follow the contract in ``tests/shared/share.json``, which both packages read.

The browser script ships with both packages, so a server whose markup differs
shows no share buttons and raises no error. Add a case to that file rather than
here.
"""

from __future__ import annotations

import json
import re
from datetime import date
from importlib import resources
from pathlib import Path

from commons._share import (
    clean_share_title,
    share_code_html,
    share_fallback_title,
    share_footer_html,
    share_title,
    share_wrap,
    truncate_title,
    write_output_bundle,
    write_static_manifest,
)
from tests._shared import load_shared_fixture

SPEC = load_shared_fixture("share")


def share_script() -> str:
    return (
        resources.files("commons")
        .joinpath("www", "commons-share", "commons-share.js")
        .read_text(encoding="utf-8")
    )


def dataset_name(attribute: str) -> str:
    """`data-output-input` as the script reads it: `dataset.outputInput`."""
    name = attribute.removeprefix("data-")
    return re.sub(r"-([a-z])", lambda m: m.group(1).upper(), name)


def test_wrapped_outputs_follow_the_shared_fixture() -> None:
    spec = SPEC["markup"]
    assert spec["wrap"]["cases"]
    for case in spec["wrap"]["cases"]:
        markup = share_wrap(case["html"], case["kind"], case["title"])
        match = re.search(r'data-commons-share="([^"]+)"', markup)
        assert match is not None
        id = match.group(1)
        assert re.match(spec["id_pattern"], id), case["name"]
        assert markup == case["expected"].replace("{id}", id), case["name"]

    script = share_script()
    assert "[data-commons-share]" in script
    for attribute in spec["wrap"]["script_reads"]:
        assert f"dataset.{dataset_name(attribute)}" in script


def test_shared_titles_follow_the_shared_fixture() -> None:
    spec = SPEC["titles"]
    assert spec["connect"]["cases"]
    for case in spec["connect"]["cases"]:
        if "repeat" in case:
            text = case["repeat"]["text"] * case["repeat"]["times"]
            assert len(share_title(text)) == case["expected_chars"], case["name"]
        else:
            assert share_title(case["input"]) == case["expected"], case["name"]
    for case in spec["fallback"]["cases"]:
        assert share_fallback_title(case["app_title"], case["noun"]) == case["expected"]
    for case in spec["clean"]["cases"]:
        assert clean_share_title(case["input"]) == case["expected"], case["name"]
    for case in spec["truncate"]["cases"]:
        cut = truncate_title(case["input"], spec["truncate"]["max_chars"])
        assert cut == case["expected"]


def test_the_share_footer_follows_the_shared_fixture() -> None:
    spec = SPEC["footer"]
    assert spec["cases"]
    for case in spec["cases"]:
        on = date.fromisoformat(case["date"])
        assert share_footer_html(case["app"], on) == case["expected"], case["name"]


def test_the_code_fold_follows_the_shared_fixture() -> None:
    spec = SPEC["code"]
    assert spec["cases"]
    for case in spec["cases"]:
        fold = share_code_html(case["kind"], case["code"], case["app_url"])
        expected = case["expected"].replace("{language}", "python")
        assert fold == expected, case["name"]


def test_a_shared_outputs_page_follows_the_shared_fixture(tmp_path: Path) -> None:
    spec = SPEC["output"]
    assert spec["cases"]
    for case in spec["cases"]:
        write_output_bundle(
            tmp_path, kind="table", title="Orders", markup=case["markup"], code=None
        )
        page = (tmp_path / "index.html").read_text(encoding="utf-8")
        head, end, body = page.partition("</head>")
        for text in case["head"]:
            assert text in head + end, case["name"]
        for text in case["body"]:
            assert text in body, case["name"]
        for text in case["body_excludes"]:
            assert text not in body, case["name"]


def test_a_static_bundles_manifest_follows_the_shared_fixture(tmp_path: Path) -> None:
    spec = SPEC["manifest"]
    assert spec["files"]
    for name, text in spec["files"].items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))

    write_static_manifest(tmp_path)

    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == spec["expected"]["version"]
    assert manifest["metadata"] == spec["expected"]["metadata"]
    assert manifest["files"] == spec["expected"]["files"]
