"""A shared copy's markup, titles, footer, code fold, stylesheets, manifest, and
reuse match the contract.

The browser script ships with both packages, so a server whose markup differs
shows no share buttons and raises no error. A copy replaced when it should be
reused orphans the links people already have. The cases live in
``tests/shared/share.json``; add a case there rather than here.
"""

from __future__ import annotations

import json
import re
from datetime import date
from importlib import resources
from pathlib import Path
from typing import Any

import pytest

from commons._connect import ConnectClient, ConnectError
from commons._connect_share import (
    SHARE_ERROR_MESSAGES,
    ShareError,
    app_people,
    grant,
    share_open,
)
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
from tests._share_fake import SERVER, share_connect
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


def test_share_controls_have_what_the_script_reads() -> None:
    pytest.importorskip("shinychat", reason="commons[shiny] is not installed")
    from commons._ui._share import (
        share_config_tag,
        share_copy_button,
        share_people_ui,
        share_results_ui,
        share_status_ui,
    )

    spec = SPEC["markup"]["controls"]
    assert spec["cases"]
    person = {"guid": "u1", "type": "user", "name": "Ada", "detail": "ada@example.com"}
    rendered = {
        "config": share_config_tag("output"),
        "pick": share_results_ui([person], "add"),
        "remove": share_people_ui(None, [person], "remove"),
        "update": share_status_ui({"text": "Changed.", "update": True}, "update"),
        "copy": share_copy_button("https://connect.example.com/x/", "copy"),
    }
    script = share_script()

    for case in spec["cases"]:
        html = str(rendered[case["name"]])
        tags = re.findall(
            rf'<[a-z]+[^>]*class="[^"]*\b{case["class"]}\b[^"]*"[^>]*>', html
        )
        assert len(tags) == 1, case["name"]
        assert f".{case['class']}" in script, case["name"]
        for attribute in case["attributes"]:
            assert f'{attribute}="' in tags[0], case["name"]
            assert f"dataset.{dataset_name(attribute)}" in script, case["name"]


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


@pytest.mark.parametrize("case", SPEC["copies"]["cases"], ids=lambda case: case["name"])
def test_sharing_again_follows_the_shared_fixture(
    monkeypatch: pytest.MonkeyPatch, case: dict[str, Any]
) -> None:
    connect = share_connect(monkeypatch)
    connect.content["earlier"] = {
        "guid": "earlier",
        "title": "Orders",
        "access_type": "acl",
        "owner_guid": case.get("copy_owner", "ada"),
    }
    # The viewer can read the copy, so only its owner decides.
    connect.permissions["earlier"] = [
        {"id": "p0", "principal_guid": "ada", "principal_type": "user"}
    ]
    if "copy_status" in case:
        connect.fail["GET content/earlier"] = case["copy_status"]
    if "role" in case:
        connect.users["ada"]["user_role"] = case["role"]
    if case.get("session_expired"):
        connect.fail["POST oauth/integrations/credentials"] = "session"

    def share() -> Any:
        return share_open("session-token", "publisher", "Orders", guid="earlier")

    if case["expected"] == "refused":
        with pytest.raises(ShareError) as refused:
            share()
        assert refused.value.reason == case["reason"]
        assert str(refused.value) == SHARE_ERROR_MESSAGES[case["reason"]]
    elif case["expected"] == "failed":
        with pytest.raises(ConnectError) as failed:
            share()
        assert failed.value.status_code == case["copy_status"]
    else:
        opened = share()
        reused = case["expected"] == "reused"
        assert opened.created is not reused
        assert (opened.content["guid"] == "earlier") is reused
    assert "earlier" in connect.content
    created = [r for r in connect.requests if r == "POST content"]
    assert len(created) == (case["expected"] == "replaced")


@pytest.mark.parametrize("case", SPEC["grant"]["cases"], ids=lambda case: case["name"])
def test_adding_someone_to_a_copy_follows_the_shared_fixture(
    monkeypatch: pytest.MonkeyPatch, case: dict[str, Any]
) -> None:
    connect = share_connect(monkeypatch)
    opened = share_open("session-token", "publisher", "Orders")
    guid = opened.content["guid"]

    grant(opened.visitor, guid, case["principal"]["guid"], case["principal"]["type"])

    (permission,) = connect.permissions[guid]
    assert {k: v for k, v in permission.items() if k != "id"} == case["expected"]


@pytest.mark.parametrize(
    "case", SPEC["audience"]["cases"], ids=lambda case: case["name"]
)
def test_the_apps_audience_follows_the_shared_fixture(
    monkeypatch: pytest.MonkeyPatch, case: dict[str, Any]
) -> None:
    directory = SPEC["audience"]["directory"]
    connect = share_connect(monkeypatch)
    connect.users = {
        guid: {
            "guid": guid,
            "username": name.lower(),
            "first_name": name,
            "last_name": "",
            "email": f"{name.lower()}@example.com",
        }
        for guid, name in directory["users"].items()
    }
    connect.groups = {
        guid: {"guid": guid, "name": group["name"]}
        for guid, group in directory["groups"].items()
    }
    connect.members = {
        guid: group["members"] for guid, group in directory["groups"].items()
    }
    connect.failing_member_pages = {
        guid: group["failing_page"]
        for guid, group in directory["groups"].items()
        if "failing_page" in group
    }
    connect.member_page_limit = directory["member_page_limit"]

    with ConnectClient(SERVER, "owner-key") as client:
        people = app_people(client, case["access"])

    if case["expected"] is None:
        assert people is None
    else:
        assert people is not None
        assert sorted(p["guid"] for p in people) == sorted(case["expected"])
        assert len(people) == len(case["expected"])
