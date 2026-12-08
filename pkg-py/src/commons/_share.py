"""Static copies a viewer shares to Posit Connect.

Connect serves a shared copy as it is, so nothing in it can reach a model or
take input. ``tests/shared/share.json`` pins the markup the browser script
reads, the titles and footer a copy has, and a bundle's manifest.
"""

from __future__ import annotations

import hashlib
import html
import io
import json
import re
import secrets
import tarfile
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

from ._artifacts._html import artifact_document_html

__all__ = [
    "bundle_archive",
    "clean_share_title",
    "share_code_html",
    "share_fallback_title",
    "share_footer_html",
    "share_title",
    "share_wrap",
    "truncate_title",
    "write_document_bundle",
    "write_document_page",
    "write_output_bundle",
    "write_static_manifest",
    "write_static_page",
]

_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)

# Only tag-like spans, so "rate < 5 vs > 3" keeps its comparison.
_TAG = re.compile(r"</?[A-Za-z][^<>]*>")


def escape(text: str) -> str:
    """``text`` escaped for HTML text and double- or single-quoted attributes."""
    return html.escape(text, quote=True).replace("&#x27;", "&#39;")


def share_wrap(markup: str, kind: str, title: str | None = None) -> str:
    """A plot or table, marked so the browser offers to share it.

    The comments around it let the server find the markup again in the turns.
    """
    id = secrets.token_hex(8)
    title = clean_share_title(title)
    titled = "" if title is None else f' data-commons-share-title="{escape(title)}"'
    return (
        f'<div class="commons-shareable" data-commons-share="{id}" '
        f'data-commons-share-kind="{kind}"{titled}><!--commons-share:{id}-->'
        f"{markup}<!--/commons-share:{id}--></div>"
    )


def clean_share_title(title: object) -> str | None:
    """A title fit for a page heading: one line of text, or None."""
    if not isinstance(title, str):
        return None
    text = " ".join(_TAG.sub("", title).split())
    return text or None


def share_title(title: str) -> str:
    """``title`` as Connect accepts it: 3 to 1024 characters on one line."""
    text = re.sub(r"[\t\n\f\r]+", " ", title).strip()
    return "Shared copy" if len(text) < 3 else text[:1024]


def share_fallback_title(app_title: str | None, noun: str) -> str:
    """The title of a conversation or output without one of its own."""
    noun = noun if noun in ("table", "conversation") else "figure"
    if not app_title:
        return f"Shared {noun}"
    return f"{app_title} ({noun})"


def truncate_title(text: str, max_chars: int = 80) -> str:
    """``text`` cut to ``max_chars``, ending in an ellipsis when it was cut."""
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1] + "…"


def share_footer_html(
    app: Mapping[str, Any] | None = None, on: date | None = None
) -> str:
    """The line closing every shared page: when, and which app it came from."""
    app = app or {}
    # The server's own date, as a viewer there would read it.
    on = on or datetime.now().astimezone().date()
    # Month names rather than `%B`, which follows the system locale.
    when = f"{_MONTHS[on.month - 1]} {on.day}, {on.year}"
    return (
        f'<footer class="commons-share-footer">Shared {when} from '
        f"{_footer_source(app)}. Results reflect the data as of that date.</footer>"
    )


def _footer_source(app: Mapping[str, Any]) -> str:
    """'the [Sales explorer](url) agent', or 'a [data agent](url)' untitled."""
    title = (app.get("title") or "").strip()
    url = app.get("url")
    if not title:
        return "a " + _app_link("data agent", url)
    agent = "" if re.search(r"\bagent$", title, re.IGNORECASE) else " agent"
    return f"the {_app_link(escape(title), url)}{agent}"


def _app_link(text: str, url: str | None) -> str:
    if not url:
        return text
    return f'<a href="{escape(url)}" target="_blank" rel="noopener">{text}</a>'


def share_code_html(kind: str, code: str | None, app_url: str | None = None) -> str:
    """The code that made a shared plot or table, folded, or ``""``."""
    if not code:
        return ""
    noun = "table" if kind == "table" else "figure"
    return (
        '<details class="commons-share-code"><summary>Code</summary><p>'
        f"The code {_app_link('the data agent', app_url)} ran to make this {noun}:"
        '</p><pre><code class="language-python">'
        f"{escape(code)}</code></pre></details>"
    )


def write_static_page(title: str, pieces: Sequence[str], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(artifact_document_html(title, pieces).encode("utf-8"))


def write_document_page(
    title: str, pieces: Sequence[str], path: Path, app: Mapping[str, Any] | None = None
) -> None:
    """A document's rendered page, closed by the footer."""
    write_static_page(title, [*pieces, share_footer_html(app)], path)


def write_document_bundle(
    directory: Path,
    title: str,
    pieces: Sequence[str],
    app: Mapping[str, Any] | None = None,
) -> None:
    """A shared document: its rendered page."""
    write_document_page(title, pieces, directory / "index.html", app)
    write_static_manifest(directory)


def write_output_bundle(
    directory: Path,
    *,
    kind: str,
    title: str,
    markup: str,
    code: str | None,
    app: Mapping[str, Any] | None = None,
) -> None:
    """A shared plot or table: the output, its code folded, and its source."""
    app = app or {}
    write_static_page(
        title,
        [
            f"<header><h1>{escape(title)}</h1></header>",
            markup,
            share_code_html(kind, code, app.get("url")),
            share_footer_html(app),
        ],
        directory / "index.html",
    )
    write_static_manifest(directory)


def write_static_manifest(directory: Path) -> None:
    """The manifest Connect reads: every other file, with its md5 checksum."""
    files = {
        path.relative_to(directory).as_posix(): {
            "checksum": hashlib.md5(
                path.read_bytes(), usedforsecurity=False
            ).hexdigest()
        }
        for path in sorted(directory.rglob("*"))
        if path.is_file() and path.relative_to(directory).as_posix() != "manifest.json"
    }
    manifest = {
        "version": 1,
        "metadata": {"appmode": "static", "primary_html": "index.html"},
        "files": files,
    }
    (directory / "manifest.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8"
    )


def bundle_archive(directory: Path) -> bytes:
    """Every file under ``directory`` as a gzipped tar, paths relative to it."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for path in sorted(directory.rglob("*")):
            if path.is_file():
                archive.add(path, arcname=path.relative_to(directory).as_posix())
    return buffer.getvalue()
