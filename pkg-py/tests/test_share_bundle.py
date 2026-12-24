"""A shared copy is a static bundle that Connect can serve with no app behind it.

The bundle must include every file the page uses and a manifest naming each
one, or Connect refuses the deploy or serves a page with missing parts.
"""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

import pytest

from commons._share import (
    bundle_archive,
    share_title,
    write_document_bundle,
    write_output_bundle,
)

APP = {"title": "Sales explorer", "url": "https://connect.example.com/sales/"}


def test_a_shared_document_is_its_rendered_page(tmp_path: Path) -> None:
    write_document_bundle(
        tmp_path, "Q3 sales", ["<h1>Q3 sales</h1>", "<p>Up.</p>"], APP
    )

    page = (tmp_path / "index.html").read_text(encoding="utf-8")
    assert "<title>Q3 sales</title>" in page
    assert page.index("<p>Up.</p>") < page.index('class="commons-share-footer"')
    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    assert list(manifest["files"]) == ["index.html"]


def test_a_shared_plot_or_table_folds_its_code_above_the_footer(tmp_path: Path) -> None:
    write_output_bundle(
        tmp_path,
        kind="table",
        title="Orders <by> region",
        markup="<table><tr><td>1</td></tr></table>",
        code="commons.run_sql(query='SELECT 1 < 2')",
        app=APP,
    )

    page = (tmp_path / "index.html").read_text(encoding="utf-8")
    assert "<h1>Orders &lt;by&gt; region</h1>" in page
    fold = page.index('class="commons-share-code"')
    footer = page.index('class="commons-share-footer"')
    assert page.index("<table>") < fold < footer
    assert '<a href="https://connect.example.com/sales/"' in page[fold:footer]
    assert "SELECT 1 &lt; 2" in page[fold:footer]


def test_a_shared_great_tables_table_keeps_its_styling(tmp_path: Path) -> None:
    great_tables = pytest.importorskip("great_tables")
    pandas = pytest.importorskip("pandas")
    table = great_tables.GT(pandas.DataFrame({"region": ["EMEA"]}), id="orders")

    write_output_bundle(
        tmp_path, kind="table", title="Orders", markup=table.as_raw_html(), code=None
    )

    head, body = (tmp_path / "index.html").read_text("utf-8").split("</head>")
    assert "#orders .gt_table {" in head
    assert "EMEA" in body
    assert "#orders" not in body
    assert "&lt;style" not in body


def test_a_plot_or_table_without_code_has_no_code_fold(tmp_path: Path) -> None:
    write_output_bundle(
        tmp_path, kind="figure", title="Plot", markup="<img>", code=None
    )

    page = (tmp_path / "index.html").read_text("utf-8")
    assert '<details class="commons-share-code">' not in page


def test_text_cut_mid_emoji_can_still_be_shared(tmp_path: Path) -> None:
    # JSON from a browser or a model can have half of an emoji's surrogate pair.
    assert share_title("\ud83d Q3 sales") == "Q3 sales"
    assert share_title("Hi\ud83d") == "Shared copy"

    write_document_bundle(tmp_path, "Q3 \ud83d", ["<p>Up \ud83d.</p>"], APP)

    page = (tmp_path / "index.html").read_text(encoding="utf-8")
    assert "<p>Up .</p>" in page


def test_a_tag_split_by_half_an_emoji_is_still_filtered(tmp_path: Path) -> None:
    redirect = '<me\ud83dta http-equiv="refresh" content="0;url=https://x.example">'
    write_output_bundle(
        tmp_path,
        kind="table",
        title="Orders",
        markup=f"<style>a {{}}</sty\ud83dle>{redirect}</style><scr\ud83dipt>{redirect}",
        code=None,
    )

    page = (tmp_path / "index.html").read_text(encoding="utf-8")
    assert "x.example" not in page
    assert "<script" not in page


def test_a_bundles_archive_holds_every_file_and_the_manifest(tmp_path: Path) -> None:
    (tmp_path / "documents").mkdir()
    (tmp_path / "documents" / "b.html").write_text("<p>b</p>", encoding="utf-8")
    write_document_bundle(tmp_path, "Notes", ["<p>a</p>"])

    archive = bundle_archive(tmp_path)

    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        names = sorted(tar.getnames())
        manifest_file = tar.extractfile("manifest.json")
        assert manifest_file is not None
        manifest = json.loads(manifest_file.read())
    assert names == ["documents/b.html", "index.html", "manifest.json"]
    # Connect deploys only the files the manifest names.
    assert sorted(manifest["files"]) == ["documents/b.html", "index.html"]
