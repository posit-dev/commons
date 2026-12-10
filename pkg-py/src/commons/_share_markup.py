"""The wrapper that marks a plot or table in a tool's display as shareable.

The browser script offers a share button for each wrapper, and the server
finds the wrapped markup again in the turns by the id in its comments.
"""

from __future__ import annotations

import html
import re
import secrets

__all__ = ["clean_share_title", "escape", "share_wrap"]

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
